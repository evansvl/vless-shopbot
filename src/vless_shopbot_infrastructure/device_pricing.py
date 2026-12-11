"""Фиксированная покупка устройств с сохранением стоимости оплаченных сегментов."""

from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D

from vless_shopbot_core.devices import device_surcharge
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.pricing import money

from .legacy_catalog_valuation import supported


def _saved_device_delta(basis, product_id, devices, extra_devices):
    terms = basis.get("device_terms", {}).get(product_id)
    if not terms or type(terms.get("included")) is not int:
        raise ValueError("unknown device terms")
    if terms.get("rules") == []:
        # A fixed extra slot is purchased even when the panel has fewer slots than the catalog includes.
        unit = D(terms["price"])
        if not unit.is_finite() or unit <= 0:
            raise ValueError("unknown fixed device value")
        return unit * extra_devices
    before = max(0, devices - terms["included"])
    after = max(0, devices + extra_devices - terms["included"])
    return device_surcharge(after, terms.get("rules"), terms.get("price")) - device_surcharge(
        before, terms.get("rules"), terms.get("price")
    )


def fixed_remaining_terms(segments, moment, product, extra_devices, *, accepted_charge=None):
    price = product.extra_device_price
    if price is None or product.currency != "RUB" or price <= 0:
        raise DomainError("device_price_unknown", "Настройте рублёвую цену дополнительного устройства.", 409)
    charge = money(price * extra_devices) if accepted_charge is None else money(accepted_charge)
    durations = [
        max(D(0), D(str((seg.ends_at - max(moment, seg.starts_at)).total_seconds()))) for seg in segments
    ]
    total = sum(durations)
    if not total:
        raise DomainError("no_paid_segment", "Нет действующего оплаченного периода.", 409)
    adjustments, allocated = [], D(0)
    for index, (segment, duration) in enumerate(zip(segments, durations, strict=True)):
        old = {k: v for k, v in segment.price_basis.items() if k != "device_segment_adjustments"}
        if (
            not supported(segment)
            or old.get("currency") != product.currency
            or not old.get("products")
            or not old.get("period_days")
            or segment.devices + extra_devices > 100
        ):
            raise DomainError(
                "valuation_unknown",
                "Стоимость оставшихся оплаченных периодов требует проверки владельцем.",
                409,
            )
        portion = (
            charge - allocated
            if index == len(segments) - 1
            else (charge * duration / total).quantize(D(".01"), rounding=ROUND_FLOOR)
        )
        allocated += portion
        # Full-period price basis represents only remaining value. Normalize the fixed
        # contribution by its actual paid time instead of treating 50 as a monthly price.
        increment = portion * D(old["period_days"] * 86400) / duration if duration else D(0)

        try:
            source_delta = _saved_device_delta(old, segment.product_id, segment.devices, extra_devices)
            if source_delta <= 0:
                raise ValueError("unknown source device value")
        except (ValueError, TypeError, KeyError):
            raise DomainError(
                "valuation_unknown",
                "Сопоставимая стоимость ранее оплаченных устройств требует проверки владельцем.",
                409,
            ) from None
        products = {}
        for pid, value in old["products"].items():
            try:
                target_delta = _saved_device_delta(old, pid, segment.devices, extra_devices)
            except (ValueError, TypeError, KeyError):
                # Unknown comparable tiers remain unavailable for conversion; they
                # cannot manufacture free device value or block the known source tier.
                continue
            products[pid] = str(D(value) + increment * target_delta / source_delta)
        basis = old | {
            "products": products,
            "device_pricing_included": True,
            "device_adjustments": list(old.get("device_adjustments", []))
            + [
                {
                    "pricing": "fixed_remaining_term_v9",
                    "before_devices": segment.devices,
                    "after_devices": segment.devices + extra_devices,
                    "charge": str(portion),
                    "period_charge": str(charge),
                    "unit_price": str(price),
                    "remaining_seconds": str(duration),
                }
            ],
        }
        adjustments.append(
            {
                "segment_id": segment.id,
                "devices": segment.devices + extra_devices,
                "charge": str(portion),
                "basis": basis,
            }
        )
    return charge, adjustments


# Devices of a tariff by spec 3.3 (owner decisions 30.11.2026, plan 10.3), shared by the cabinet
# and the store ports: devices chosen at a purchase or renewal, carried over a tariff change and
# bought for the rest of a running term.

DEVICE_LIMIT = 100
"""The general limit of devices of one subscription (spec 3.3 `tenant_plans.max_devices`)."""
MIDTERM_MONTH_SECONDS = 30 * 86400
"""The month of a mid-term device purchase: 30 days (owner, 30.11.2026)."""


def sells_devices(product):
    """Whether the tariff sells extra devices: it has a positive price of one (spec 3.3)."""
    return product.extra_device_price is not None and product.extra_device_price > 0


def device_ceiling(product):
    """The most devices a subscription of the tariff may have, the included ones counted.

    There is no per-tariff maximum yet (`max_devices` comes with shop_0030): a tariff that sells
    extra devices goes up to the general limit, one that does not stays at its included number.
    """
    return DEVICE_LIMIT if sells_devices(product) else product.included_devices


def chosen_devices(product, requested):
    """The devices a purchase or renewal asks for on `product`: from the included number up to
    the ceiling (spec 3.3 «Сколько устройств?»); anything else is `devices_invalid`."""
    if type(requested) is not int or not product.included_devices <= requested <= device_ceiling(product):
        raise DomainError("devices_invalid", "Выберите доступное число устройств.", 400)
    return requested


def carried_devices(old_product, new_product, devices):
    """Devices after a tariff change (spec 3.3): the new tariff's included ones plus the extra
    devices kept, when the new tariff sells them and they fit its ceiling; otherwise fewer, and
    none on a tariff that does not sell them."""
    extras = max(0, devices - old_product.included_devices) if old_product is not None else 0
    if not sells_devices(new_product):
        extras = 0
    return min(new_product.included_devices + extras, device_ceiling(new_product))


def midterm_device_charge(unit_price, count, remaining_seconds):
    """Extra devices for the rest of a running term (spec 3.3): `unit × N × rest / 30 days`,
    exact until the end and rounded up to the ruble once."""
    if count <= 0 or remaining_seconds <= 0:
        return D("0.00")
    exact = D(str(unit_price)) * count * D(str(remaining_seconds)) / D(MIDTERM_MONTH_SECONDS)
    return exact.to_integral_value(rounding=ROUND_CEILING).quantize(D("0.01"))


def catalog_month_price(product, devices):
    """A month (30 days) of the tariff with `devices` at its current prices, or None without the
    tariff; extra devices count only where the tariff sells them (spec 3.3)."""
    if product is None or product.price is None:
        return None
    extras = max(0, devices - product.included_devices) if sells_devices(product) else 0
    return D(str(product.price)) + (D(str(product.extra_device_price)) * extras if extras else D(0))


def catalog_basis(products, product, devices):
    """A price basis of a month at the current catalog prices with `devices` devices: what an
    upgraded gift segment is worth from then on (`tier_change`)."""
    priced, plans, terms = {}, {}, {}
    for item in products:
        if getattr(item, "currency", "RUB") != getattr(product, "currency", "RUB"):
            continue
        plans[item.id] = str(D(str(item.price)))
        terms[item.id] = {
            "included": item.included_devices,
            "price": str(item.extra_device_price) if item.extra_device_price is not None else None,
            "rules": [],
        }
        if devices <= item.included_devices or sells_devices(item):
            priced[item.id] = str(catalog_month_price(item, devices))
    return {
        "currency": getattr(product, "currency", "RUB"),
        "period_days": MIDTERM_MONTH_SECONDS // 86400,
        "months": 1,
        "products": priced,
        "plan_products": plans,
        "device_terms": terms,
        "device_price_factor": "1",
        "device_pricing_included": True,
        "source": "gift_upgrade_catalog",
    }


def valued_basis(basis):
    """Whether a segment that is not a paid one carries a price basis (an upgraded gift)."""
    return (
        isinstance(basis, dict)
        and bool(basis.get("products"))
        and type(basis.get("period_days")) is int
        and basis["period_days"] > 0
    )


def product_value(basis, product_id, from_devices, to_devices):
    """The full-period price of `product_id` with `to_devices` devices in a paid segment's price
    basis, or None when the basis cannot tell.

    `basis["products"]` prices every tariff with the segment's own `from_devices` (the price at
    the time of the payment, its discounts included). Another number of devices moves the price
    by the tariff's extra-device price of that time (`device_terms`) for each extra device, with
    the basis' months and device discount factor; a tariff without extra devices is its
    `plan_products` price, written by quotes since the tariff change by spec 3.3. The result is
    exact; the caller rounds the amount it charges.
    """
    products = basis.get("products") or {}
    terms = (basis.get("device_terms") or {}).get(product_id) or {}
    included = terms.get("included")
    if type(included) is not int:
        return D(products[product_id]) if from_devices == to_devices and product_id in products else None
    before, after = max(0, from_devices - included), max(0, to_devices - included)
    if before == after and product_id in products:
        return D(products[product_id])
    plan = (basis.get("plan_products") or {}).get(product_id)
    if after == 0 and plan is not None:
        return D(plan)
    price, factor, months = terms.get("price"), basis.get("device_price_factor"), basis.get("months")
    if product_id not in products or price is None or factor is None or months is None:
        return None
    try:
        delta = D(str(price)) * D(str(months)) * D(str(factor)) * (after - before)
    except ArithmeticError:
        return None
    return D(products[product_id]) + delta if delta.is_finite() else None


def revalued_basis(basis, from_devices, to_devices):
    """The price basis of a segment whose devices change from `from_devices` to `to_devices`:
    every tariff priced with the new number where the basis can tell (`product_value`)."""
    products = {}
    for product_id in sorted(set(basis.get("products") or {}) | set(basis.get("plan_products") or {})):
        value = product_value(basis, product_id, from_devices, to_devices)
        if value is not None and value > 0:
            products[product_id] = str(value)
    return basis | {"products": products}


def renewal_device_change(segments, moment, product, before, after, charge):
    """What a renewal with another number of devices does to the segments still running.

    The new number applies at once (spec 3.3): every running or prepaid segment gets `after`
    devices. An increase is paid with `charge` (`midterm_device_charge`), spread over the paid
    segments by their remaining time like a mid-term purchase (`fixed_remaining_terms`); a
    decrease is not refunded. Price bases follow the new number where they can be valued.
    Returns one `{segment_id, devices, charge[, basis]}` per segment.
    """
    adjusted = {}
    valued = [segment for segment in segments if supported(segment)]
    if after > before and valued and charge > 0:
        try:
            _, adjustments = fixed_remaining_terms(
                valued, moment, product, after - before, accepted_charge=charge
            )
            adjusted = {item["segment_id"]: item for item in adjustments}
        except DomainError:
            adjusted = {}
    entries = []
    for segment in segments:
        entry = {"segment_id": segment.id, "devices": after, "charge": "0.00"}
        if segment.id in adjusted:
            entry |= {"charge": adjusted[segment.id]["charge"], "basis": adjusted[segment.id]["basis"]}
        elif supported(segment) and isinstance(segment.price_basis, dict):
            basis = revalued_basis(segment.price_basis, segment.devices, after)
            if segment.product_id in basis["products"]:
                entry["basis"] = basis
        entries.append(entry)
    if adjusted:
        # Rounding of the allocation stays on the last paid segment (`fixed_remaining_terms`).
        allocated = sum((D(item["charge"]) for item in entries), D(0))
        if allocated != charge:
            raise DomainError("valuation_unknown", "Не удалось распределить доплату за устройства.", 409)
    return entries


def tier_change(segments, active, moment, product, products, action):
    """An upgrade or a downgrade of every paid segment until `expires_at` (spec 4.4).

    Each segment still running moves to `product` with the devices the change keeps
    (`carried_devices`). An upgrade keeps the times and costs the difference of the full-period
    prices, the new tariff with its devices against the old one, for the rest of each segment,
    never below 0; a downgrade costs nothing and stretches (or shortens) the rest of each segment
    by the ratio of the two prices, later segments moving with it. A later segment without a paid
    price (a gift) moves to the new tariff too: an upgrade charges its difference at the current
    monthly prices of both tariffs (`catalog_month_price`) and gives it a price basis at those
    prices (`catalog_basis`), so a later change values it like paid time; a downgrade of a gift
    without one keeps its length. Returns `(exact amount, entries)`: an entry per
    segment, the active one first, with its new times, tariff, devices and basis and the numbers
    a payment method discount needs (`old_value`, `part`, `rest`).
    """
    later = [item for item in segments if item.starts_at > moment and item.id != active.id]
    total, entries, shift = D(0), [], timedelta(0)
    for segment in [active, *later]:
        begins = moment if segment is active else segment.starts_at
        rest = max(0, int((segment.ends_at - begins).total_seconds()))
        devices = carried_devices(products.get(segment.product_id), product, segment.devices)
        entry = {
            "segment_id": segment.id,
            "product_id": product.id,
            "devices": devices,
            "starts_at": segment.starts_at + shift,
            "ends_at": segment.ends_at + shift,
        }
        if segment is not active and not supported(segment) and not valued_basis(segment.price_basis):
            part = D(0)
            if action == "upgrade":
                old_month = catalog_month_price(products.get(segment.product_id), segment.devices)
                new_month = catalog_month_price(product, devices)
                if old_month is None or new_month is None:
                    raise DomainError("valuation_unknown", "Не найдены цены тарифов для подаренного срока.")
                part = max(D(0), (new_month - old_month) * D(rest) / D(MIDTERM_MONTH_SECONDS))
                total += part
                entry |= {"basis": catalog_basis(products.values(), product, devices), "gift": True}
            entries.append(entry | {"old_value": None, "part": part, "rest": rest})
            continue
        basis = segment.price_basis if isinstance(segment.price_basis, dict) else {}
        period = basis.get("period_days")
        old_value = product_value(basis, segment.product_id, segment.devices, segment.devices)
        new_value = product_value(basis, product.id, segment.devices, devices)
        if (
            old_value is None
            or new_value is None
            or old_value <= 0
            or new_value <= 0
            or type(period) is not int
            or period <= 0
        ):
            raise DomainError("valuation_unknown", "Не найдены сопоставимые оплаченные условия.")
        part = D(0)
        if action == "upgrade":
            part = max(D(0), (new_value - old_value) * D(rest) / D(period * 86400))
            total += part
        else:
            stretched = int((D(rest) * old_value / new_value).to_integral_value(rounding=ROUND_FLOOR))
            entry["ends_at"] = begins + shift + timedelta(seconds=stretched)
            shift = entry["ends_at"] - segment.ends_at
        entry["basis"] = revalued_basis(basis, segment.devices, devices)
        entries.append(entry | {"old_value": old_value, "part": part, "rest": rest})
    return total, entries
