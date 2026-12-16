"""A product's photos moving to a new address does not make the hourly sweep push it.

    python -m unittest alaiy_os_connector_shopify.shopify.tests.test_listing_moved_addresses
"""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from alaiy_os_connector_shopify.shopify.product import listing_hooks

_REAL_MODULES = {
    name: module for name, module in sys.modules.items()
    if name == "frappe" or name.startswith(("frappe.", "alaiy_os_connector_shopify"))
}


class Shop:
    """Stored push fingerprints and the photo address each product's push would send."""

    def __init__(self, **products):
        self.address = {name: "/files/a.png" for name in products}
        self.stored = {name: self.fingerprint(name) if in_sync else "an edit waiting"
                       for name, in_sync in products.items()}

    def fingerprint(self, name):
        return f"{name}:{self.address[name]}"

    def push_state(self, name):
        return SimpleNamespace(name=f"entity-{name}", erpnext_fingerprint=self.stored[name]), self.fingerprint(name)

    def set_value(self, doctype, entity_name, field, value, update_modified=True):
        self.stored[entity_name.removeprefix("entity-")] = value

    def needs_push(self, name):
        return self.stored[name] != self.fingerprint(name)


class TestAddressesMoving(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(sys.modules, _REAL_MODULES)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _move(self, shop):
        with (
            patch.object(listing_hooks, "_products_reading", lambda rows: sorted(shop.address)),
            patch.object(listing_hooks, "_push_state", shop.push_state),
            patch.object(listing_hooks.frappe, "db", SimpleNamespace(set_value=shop.set_value)),
        ):
            with listing_hooks.addresses_moving([("tabShopify Listing Variant", "variant_image", "row")]):
                for name in shop.address:
                    shop.address[name] = "https://bucket/a-png.jpg"

    def test_a_product_in_sync_stays_in_sync_after_its_photo_moves(self):
        shop = Shop(RING=True)
        self._move(shop)
        self.assertFalse(shop.needs_push("RING"))

    def test_a_product_with_an_edit_waiting_still_pushes(self):
        shop = Shop(RING=True, NECKLACE=False)
        self._move(shop)
        self.assertFalse(shop.needs_push("RING"))
        self.assertTrue(shop.needs_push("NECKLACE"))
        self.assertEqual(shop.stored["NECKLACE"], "an edit waiting")


if __name__ == "__main__":
    unittest.main()
