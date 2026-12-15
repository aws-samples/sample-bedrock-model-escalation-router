"""Plain-text stock report."""


def format_report(inventory):
    lines = ["SKU      NAME                 QTY   PRICE"]
    for sku, item in sorted(inventory.items.items()):
        lines.append(f"{sku:<8} {item['name']:<20} {item['qty']:>4} {item['price']}")
    lines.append(f"Total value: {inventory.total_value()}")
    return "\n".join(lines)
