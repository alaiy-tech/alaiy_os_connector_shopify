"""Rules of the store changes, against a fake store. Runs with plain unittest, no bench."""

import copy
import importlib.util
import pathlib
import unittest

_path = pathlib.Path(__file__).parents[1] / "store_actions.py"
_spec = importlib.util.spec_from_file_location("store_actions", _path)
actions = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(actions)

ORDER = {
	"id": "o1", "name": "#1001", "cancelledAt": None,
	"totalReceivedSet": {"shopMoney": {"amount": "50.00", "currencyCode": "USD"}},
	"totalRefundedSet": {"shopMoney": {"amount": "10.00"}},
	"fulfillmentOrders": {"nodes": [{"id": "fo1", "status": "OPEN"}]},
	"fulfillments": [],
	"transactions": [{"id": "t1", "kind": "SALE", "status": "SUCCESS", "gateway": "g",
		"amountSet": {"shopMoney": {"amount": "50.00"}}}],
}


class Store:
	def __init__(self, order=ORDER):
		self.order, self.writes = copy.deepcopy(order), []

	def __call__(self, query, variables):
		if query is actions.ORDER:
			return {"orders": {"nodes": [self.order]}}
		self.writes.append(variables)
		return {"x": {"userErrors": []}}


class TestActions(unittest.TestCase):
	def test_planning_never_writes(self):
		store = Store()
		actions.plan_with(store, "cancel_order", {"order_number": "1001"})
		actions.plan_with(store, "refund_order", {"order_number": "#1001", "amount": "40"})
		self.assertEqual(store.writes, [])

	def test_refund_cannot_exceed_what_is_left(self):
		for amount in ("40.01", "0", "-1", "nan", "abc"):
			with self.assertRaises(actions.ActionError):
				actions.plan_with(Store(), "refund_order", {"order_number": "1001", "amount": amount})

	def test_change_is_refused_if_the_store_moved(self):
		store = Store()
		summary = actions.plan_with(store, "fulfil_order", {"order_number": "1001", "tracking_number": "A"})
		store.order["cancelledAt"] = "now"
		with self.assertRaises(actions.ActionError):
			actions.run_with(store, "fulfil_order", {"order_number": "1001", "tracking_number": "A"}, "k", summary)
		self.assertEqual(store.writes, [])

	def test_cancel_never_refunds(self):
		store = Store()
		summary = actions.plan_with(store, "cancel_order", {"order_number": "1001"})
		actions.run_with(store, "cancel_order", {"order_number": "1001"}, "k", summary)
		self.assertNotIn("refundMethod", store.writes[0])
		self.assertNotIn("refund", actions.CANCEL.lower())

	def test_every_change_refuses_empty_input(self):
		for kind in actions.ACTIONS:
			store = Store()
			with self.assertRaises(actions.ActionError, msg=kind):
				actions.plan_with(store, kind, {})
			self.assertEqual(store.writes, [], kind)

	def test_a_missing_permission_is_refused_with_the_link_to_grant_it(self):
		granted = lambda query, variables: {"currentAppInstallation": {"accessScopes": [{"handle": "read_orders"}]}}
		with self.assertRaisesRegex(actions.ActionError, "https://grant"):
			actions.require_scope(granted, "write_gift_cards", lambda: "https://grant")
		actions.require_scope(granted, "read_orders", lambda: "https://grant")

	def test_every_permission_belongs_to_a_change(self):
		self.assertLessEqual(set(actions.NEEDS), set(actions.ACTIONS))

	def test_a_variant_without_a_sku_is_found_by_its_id(self):
		variant = {"id": "gid://shopify/ProductVariant/7", "sku": "", "price": "1.00",
			"product": {"id": "p1", "title": "Board"}}
		asked = []

		def store(query, variables):
			asked.append(variables)
			return {"productVariants": {"nodes": [variant]}}

		summary = actions.plan_with(store, "set_price", {"sku": variant["id"], "price": "2"})
		self.assertEqual(asked, [{"q": "id:7"}])
		self.assertIn("1.00 to 2.00", summary)


if __name__ == "__main__":
	unittest.main()
