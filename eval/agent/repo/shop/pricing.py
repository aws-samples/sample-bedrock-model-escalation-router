"""Price rules."""


def apply_discount(price, discount):
    """Price after a fractional discount, e.g. 0.2 for 20% off."""
    return price * (1 - discount)


def bulk_price(price, qty):
    """10% off from 10 units, 20% off from 100 units."""
    if qty >= 100:
        return apply_discount(price, 0.2)
    if qty >= 10:
        return apply_discount(price, 0.1)
    return price
