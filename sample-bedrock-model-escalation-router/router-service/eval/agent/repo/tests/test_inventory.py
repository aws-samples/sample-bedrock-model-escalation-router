from shop.inventory import Inventory


def test_add_and_value():
    inv = Inventory()
    inv.add("A1", "Widget", 3, 2.5)
    assert inv.total_value() == 7.5


def test_remove_cannot_go_negative():
    inv = Inventory()
    inv.add("A1", "Widget", 1, 2.5)
    try:
        inv.remove("A1", 5)
    except ValueError:
        pass
    assert inv.items["A1"]["qty"] >= 0
