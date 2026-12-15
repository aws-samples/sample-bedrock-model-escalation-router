"""Stock levels and their value."""

from shop.pricing import apply_discount


class Inventory:
    def __init__(self):
        self.items = {}   # sku -> {"name": str, "qty": int, "price": float}

    def add(self, sku, name, qty, price):
        item = self.items.setdefault(sku, {"name": name, "qty": 0, "price": price})
        item["qty"] += qty
        item["price"] = price

    def remove(self, sku, qty):
        # BUG: lets stock go negative.
        self.items[sku]["qty"] -= qty

    def total_value(self, discount=0.0):
        """Value of all stock at current prices, after an optional discount (0.0-1.0)."""
        return sum(apply_discount(i["price"], discount) * i["qty"] for i in self.items.values())
