"""
Changes to one connected store, for any app that wants to offer them to its users.

Call `plan` to describe a change without writing anything, and `run` to perform it once a person
has confirmed that description. Both take the name of a Shopify Connection; deciding who may act
on which connection is the caller's job.

The rules are written against `execute(query, variables) -> data`, so they are testable without
a bench or a store.
"""

import re
from datetime import datetime, timezone


class ActionError(ValueError):
	"""Said to the seller as is."""


VARIANT = """query Variant($q: String!) { productVariants(first: 2, query: $q) { nodes {
 id sku price inventoryItem { id inventoryLevels(first: 20) { nodes { location { id name }
 quantities(names: ["available"]) { quantity } } } } product { id title status } } } }"""

ORDER = """query Order($q: String!) { orders(first: 2, query: $q) { nodes {
 id name cancelledAt displayFulfillmentStatus displayFinancialStatus
 totalReceivedSet { shopMoney { amount currencyCode } } totalRefundedSet { shopMoney { amount } }
 fulfillmentOrders(first: 20) { nodes { id status } }
 fulfillments { id status trackingInfo { number company } }
 transactions { id kind status gateway amountSet { shopMoney { amount } } } } } }"""

PRODUCT_UPDATE = """mutation ProductUpdate($product: ProductUpdateInput!) {
 productUpdate(product: $product) { userErrors { field message } } }"""

PRICE_UPDATE = """mutation Price($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
 productVariantsBulkUpdate(productId: $productId, variants: $variants) { userErrors { field message } } }"""

STOCK_SET = """mutation Stock($input: InventorySetQuantitiesInput!, $key: String!) {
 inventorySetQuantities(input: $input) @idempotent(key: $key) { userErrors { field message } } }"""

FULFIL = """mutation Fulfil($fulfillment: FulfillmentInput!) {
 fulfillmentCreate(fulfillment: $fulfillment) { userErrors { field message } } }"""

TRACKING = """mutation Tracking($fulfillmentId: ID!, $trackingInfoInput: FulfillmentTrackingInput!, $notifyCustomer: Boolean) {
 fulfillmentTrackingInfoUpdate(fulfillmentId: $fulfillmentId, trackingInfoInput: $trackingInfoInput,
 notifyCustomer: $notifyCustomer) { userErrors { field message } } }"""

CANCEL = """mutation Cancel($orderId: ID!, $reason: OrderCancelReason!, $restock: Boolean!, $notifyCustomer: Boolean!) {
 orderCancel(orderId: $orderId, reason: $reason, restock: $restock,
 notifyCustomer: $notifyCustomer) { orderCancelUserErrors { field message } } }"""

REFUND = """mutation Refund($input: RefundInput!, $key: String!) {
 refundCreate(input: $input) @idempotent(key: $key) { userErrors { field message } } }"""


COLLECTION = """query Collection($q: String!) { collections(first: 5, query: $q) { nodes {
 id title ruleSet { appliedDisjunctively } } } }"""

CUSTOMER = """query Customer($q: String!) { customers(first: 2, query: $q) { nodes { id displayName } } }"""

RETURNABLE = """query Returnable($orderId: ID!) { returnableFulfillments(orderId: $orderId, first: 10) { nodes {
 returnableFulfillmentLineItems(first: 50) { nodes { quantity
 fulfillmentLineItem { id lineItem { sku } } } } } } }"""

PRODUCT_CREATE = """mutation Create($input: ProductSetInput!) {
 productSet(input: $input, synchronous: true) { userErrors { field message } } }"""

COLLECTION_CREATE = """mutation NewCollection($collection: CollectionCreateInput!) {
 collectionCreate(collection: $collection) { collection { id } userErrors { field message } } }"""

COLLECTION_ADD = """mutation AddToCollection($id: ID!, $productIds: [ID!]!) {
 collectionAddProducts(id: $id, productIds: $productIds) { userErrors { field message } } }"""

DISCOUNT = """mutation Discount($basicCodeDiscount: DiscountCodeBasicInput!) {
 discountCodeBasicCreate(basicCodeDiscount: $basicCodeDiscount) { userErrors { field message } } }"""

DRAFT_ORDER = """mutation Draft($input: DraftOrderInput!) {
 draftOrderCreate(input: $input) { userErrors { field message } } }"""

TAGS = """mutation Tag($id: ID!, $tags: [String!]!) {
 tagsAdd(id: $id, tags: $tags) { userErrors { field message } } }"""

ORDER_NOTE = """mutation Note($input: OrderInput!) {
 orderUpdate(input: $input) { userErrors { field message } } }"""

MARK_PAID = """mutation Paid($input: OrderMarkAsPaidInput!) {
 orderMarkAsPaid(input: $input) { userErrors { field message } } }"""

HOLD = """mutation Hold($id: ID!, $fulfillmentHold: FulfillmentOrderHoldInput!) {
 fulfillmentOrderHold(id: $id, fulfillmentHold: $fulfillmentHold) { userErrors { field message } } }"""

RELEASE = """mutation Release($id: ID!) {
 fulfillmentOrderReleaseHold(id: $id) { userErrors { field message } } }"""

RETURN = """mutation Return($returnInput: ReturnInput!) {
 returnCreate(returnInput: $returnInput) { userErrors { field message } } }"""


def _need(params, name):
	value = str(params.get(name) or "").strip()
	if not value:
		raise ActionError(f"'{name}' is required for this change.")
	return value


def _quoted(value):
	return '"' + value.replace("\\", "").replace('"', "") + '"'


def _variant(execute, params):
	sku = _need(params, "sku")
	nodes = execute(VARIANT, {"q": f"sku:{_quoted(sku)}"})["productVariants"]["nodes"]
	nodes = [n for n in nodes if (n.get("sku") or "").lower() == sku.lower()]
	if not nodes:
		raise ActionError(f"No product with SKU {sku} in this store.")
	if len(nodes) > 1:
		raise ActionError(f"More than one product has SKU {sku}. Change it in Shopify, or give each its own SKU.")
	return nodes[0]


def _order(execute, params):
	number = _need(params, "order_number").lstrip("#")
	nodes = execute(ORDER, {"q": f"name:{_quoted('#' + number)}"})["orders"]["nodes"]
	nodes = [n for n in nodes if n["name"].lstrip("#") == number]
	if len(nodes) != 1:
		raise ActionError(f"Order {number} was not found in this store.")
	return nodes[0]


def _check(data, key="userErrors"):
	errors = next(iter(data.values()), {}).get(key) or []
	if errors:
		raise ActionError("Shopify refused: " + "; ".join(e["message"] for e in errors))


def _tracking(params):
	info = {"number": _need(params, "tracking_number")}
	if params.get("carrier"):
		info["company"] = str(params["carrier"])
	return info


# Every function below returns (summary, apply). `apply(key)` writes; `key` is stable per
# confirmed change so Shopify can drop a repeat.


def _update_product(execute, params):
	variant = _variant(execute, params)
	product = variant["product"]
	change = {"id": product["id"]}
	parts = []
	if params.get("title"):
		change["title"] = str(params["title"])
		parts.append(f"title '{product['title']}' to '{change['title']}'")
	if params.get("description"):
		change["descriptionHtml"] = str(params["description"])
		parts.append("description replaced")
	if params.get("status"):
		status = str(params["status"]).upper()
		if status not in ("ACTIVE", "DRAFT", "ARCHIVED"):
			raise ActionError("Status must be ACTIVE, DRAFT or ARCHIVED.")
		change["status"] = status
		parts.append(f"status {product['status']} to {status}")
	if not parts:
		raise ActionError("Say what to change: title, description or status.")
	return (
		f"Update {product['title']}: {', '.join(parts)}",
		lambda key: _check(execute(PRODUCT_UPDATE, {"product": change})),
	)


def _number(params, name, cast):
	try:
		value = cast(str(params.get(name)).strip())
	except (TypeError, ValueError):
		raise ActionError(f"'{name}' must be a number.") from None
	if value < 0 or value != value or value == float("inf"):
		raise ActionError(f"'{name}' must be zero or more.")
	return value


def _set_price(execute, params):
	variant = _variant(execute, params)
	price = f"{_number(params, 'price', float):.2f}"
	variables = {"productId": variant["product"]["id"], "variants": [{"id": variant["id"], "price": price}]}
	return (
		f"Price of {variant['product']['title']} ({variant['sku']}): {variant['price']} to {price}",
		lambda key: _check(execute(PRICE_UPDATE, variables)),
	)


def _set_stock(execute, params):
	variant = _variant(execute, params)
	quantity = _number(params, "quantity", int)
	item = variant["inventoryItem"]
	levels = item["inventoryLevels"]["nodes"]
	wanted = str(params.get("location") or "").strip().lower()
	if wanted:
		levels = [l for l in levels if l["location"]["name"].lower() == wanted]
	if len(levels) != 1:
		names = ", ".join(l["location"]["name"] for l in item["inventoryLevels"]["nodes"]) or "none"
		raise ActionError(f"Say which location. This product is stocked at: {names}.")
	level = levels[0]
	before = level["quantities"][0]["quantity"]
	variables = {
		"input": {
			"name": "available",
			"reason": "correction",
			"quantities": [
				{
					"inventoryItemId": item["id"],
					"locationId": level["location"]["id"],
					"quantity": quantity,
					# Shopify refuses the write if the stock moved after the seller saw the card.
					"changeFromQuantity": before,
				}
			],
		}
	}
	return (
		f"Stock of {variant['product']['title']} ({variant['sku']}) at {level['location']['name']}: {before} to {quantity}",
		lambda key: _check(execute(STOCK_SET, {**variables, "key": key})),
	)


def _fulfil_order(execute, params):
	order = _order(execute, params)
	open_ids = [f["id"] for f in order["fulfillmentOrders"]["nodes"] if f["status"] in ("OPEN", "IN_PROGRESS")]
	if order["cancelledAt"] or not open_ids:
		raise ActionError(f"Order {order['name']} has nothing left to ship.")
	tracking = _tracking(params)
	fulfillment = {
		"lineItemsByFulfillmentOrder": [{"fulfillmentOrderId": i} for i in open_ids],
		"trackingInfo": tracking,
		"notifyCustomer": bool(params.get("notify_customer", True)),
	}
	note = "customer is emailed" if fulfillment["notifyCustomer"] else "customer is not emailed"
	return (
		f"Mark order {order['name']} shipped, tracking {tracking['number']} ({note})",
		lambda key: _check(execute(FULFIL, {"fulfillment": fulfillment})),
	)


def _update_tracking(execute, params):
	order = _order(execute, params)
	live = [f for f in order["fulfillments"] if f["status"] != "CANCELLED"]
	if len(live) != 1:
		raise ActionError(f"Order {order['name']} has {len(live)} shipments; change its tracking in Shopify.")
	tracking = _tracking(params)
	variables = {
		"fulfillmentId": live[0]["id"],
		"trackingInfoInput": tracking,
		"notifyCustomer": bool(params.get("notify_customer", True)),
	}
	return (
		f"Change tracking on order {order['name']} to {tracking['number']}",
		lambda key: _check(execute(TRACKING, variables)),
	)


def _cancel_order(execute, params):
	order = _order(execute, params)
	if order["cancelledAt"]:
		raise ActionError(f"Order {order['name']} is already cancelled.")
	restock = bool(params.get("restock", True))
	variables = {
		"orderId": order["id"],
		"reason": "OTHER",
		# No refundMethod: money is a separate, separately confirmed change.
		"restock": restock,
		"notifyCustomer": bool(params.get("notify_customer", True)),
	}
	return (
		f"Cancel order {order['name']} ({'restock items' if restock else 'do not restock'}, no refund)",
		lambda key: _check(execute(CANCEL, variables), "orderCancelUserErrors"),
	)


def _refund_order(execute, params):
	order = _order(execute, params)
	amount = _number(params, "amount", float)
	money = order["totalReceivedSet"]["shopMoney"]
	left = float(money["amount"]) - float(order["totalRefundedSet"]["shopMoney"]["amount"])
	if not 0 < amount <= left + 0.001:
		raise ActionError(f"The amount must be above 0 and at most {left:.2f} {money['currencyCode']}.")
	paid = [
		t
		for t in order["transactions"]
		if t["kind"] in ("SALE", "CAPTURE") and t["status"] == "SUCCESS"
		and float(t["amountSet"]["shopMoney"]["amount"]) >= amount - 0.001
	]
	if not paid:
		raise ActionError("No single payment covers this amount. Refund it in Shopify.")
	refund = {
		"orderId": order["id"],
		"transactions": [
			{
				"orderId": order["id"],
				"parentId": paid[0]["id"],
				"kind": "REFUND",
				"gateway": paid[0]["gateway"],
				"amount": f"{amount:.2f}",
			}
		],
	}
	return (
		f"Refund {amount:.2f} {money['currencyCode']} on order {order['name']}",
		lambda key: _check(execute(REFUND, {"input": refund, "key": key})),
	)


def _create_product(execute, params):
	title, sku = _need(params, "title"), _need(params, "sku")
	price = f"{_number(params, 'price', float):.2f}"
	if execute(VARIANT, {"q": f"sku:{_quoted(sku)}"})["productVariants"]["nodes"]:
		raise ActionError(f"SKU {sku} is already in use in this store.")
	option = {"optionName": "Title", "name": "Default Title"}
	product = {
		"title": title,
		"descriptionHtml": str(params.get("description") or ""),
		"status": "DRAFT",
		"productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
		"variants": [{"optionValues": [option], "price": price, "sku": sku}],
	}
	return (
		f"Create draft product '{title}', SKU {sku}, price {price}",
		lambda key: _check(execute(PRODUCT_CREATE, {"input": product})),
	)


def _add_to_collection(execute, params):
	variant = _variant(execute, params)
	name = _need(params, "collection")
	found = execute(COLLECTION, {"q": f"title:{_quoted(name)}"})["collections"]["nodes"]
	found = [c for c in found if c["title"].lower() == name.lower()]
	product = variant["product"]
	if not found:

		def create(key):
			made = execute(COLLECTION_CREATE, {"collection": {"title": name}})
			_check(made)
			new_id = made["collectionCreate"]["collection"]["id"]
			_check(execute(COLLECTION_ADD, {"id": new_id, "productIds": [product["id"]]}))

		return f"Create collection '{name}' and add {product['title']} to it", create
	if found[0]["ruleSet"]:
		raise ActionError(f"'{found[0]['title']}' is filled by rules, so products can't be added by hand.")
	variables = {"id": found[0]["id"], "productIds": [product["id"]]}
	return (
		f"Add {product['title']} to collection '{found[0]['title']}'",
		lambda key: _check(execute(COLLECTION_ADD, variables)),
	)


def _create_discount(execute, params):
	code = _need(params, "code").upper()
	percent = _number(params, "percent", float)
	if not 0 < percent <= 100:
		raise ActionError("The discount must be above 0 and at most 100 percent.")
	ends = str(params.get("ends_on") or "").strip()
	if ends and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ends):
		raise ActionError("Give the end date as YYYY-MM-DD.")
	once = bool(params.get("once_per_customer", True))

	def apply(key):
		discount = {
			"title": code,
			"code": code,
			"startsAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
			"context": {"all": "ALL"},
			"customerGets": {"value": {"percentage": percent / 100}, "items": {"all": True}},
			"appliesOncePerCustomer": once,
		}
		if ends:
			discount["endsAt"] = f"{ends}T23:59:59Z"
		_check(execute(DISCOUNT, {"basicCodeDiscount": discount}))

	until = f"until {ends}" if ends else "with no end date"
	limit = "once per customer" if once else "unlimited uses"
	return f"Create code {code}: {percent:g}% off everything, {limit}, {until}", apply


def _draft_order(execute, params):
	variant = _variant(execute, params)
	quantity = _number(params, "quantity", int)
	if not quantity:
		raise ActionError("The quantity must be at least 1.")
	draft = {"lineItems": [{"variantId": variant["id"], "quantity": quantity}]}
	buyer = str(params.get("email") or "").strip()
	if buyer:
		draft["email"] = buyer
	return (
		f"Create draft order: {quantity} x {variant['product']['title']} ({variant['sku']}) "
		f"at {variant['price']} each{f' for {buyer}' if buyer else ''} (nothing is sent or charged)",
		lambda key: _check(execute(DRAFT_ORDER, {"input": draft})),
	)


def _tags(params):
	tags = [t.strip() for t in str(params.get("tags") or "").split(",") if t.strip()]
	if not tags:
		raise ActionError("Say which tags to add.")
	return tags


def _tag_order(execute, params):
	order, tags = _order(execute, params), _tags(params)
	return (
		f"Add tags {', '.join(tags)} to order {order['name']}",
		lambda key: _check(execute(TAGS, {"id": order["id"], "tags": tags})),
	)


def _tag_customer(execute, params):
	email, tags = _need(params, "email"), _tags(params)
	found = execute(CUSTOMER, {"q": f"email:{_quoted(email)}"})["customers"]["nodes"]
	if len(found) != 1:
		raise ActionError(f"No single customer with the email {email}.")
	return (
		f"Add tags {', '.join(tags)} to customer {found[0]['displayName']} ({email})",
		lambda key: _check(execute(TAGS, {"id": found[0]["id"], "tags": tags})),
	)


def _order_note(execute, params):
	order, note = _order(execute, params), _need(params, "note")
	return (
		f"Replace the note on order {order['name']} with: {note}",
		lambda key: _check(execute(ORDER_NOTE, {"input": {"id": order["id"], "note": note}})),
	)


def _mark_paid(execute, params):
	order = _order(execute, params)
	if order["cancelledAt"] or order["displayFinancialStatus"] not in ("PENDING", "AUTHORIZED", "PARTIALLY_PAID"):
		raise ActionError(f"Order {order['name']} is not waiting for payment.")
	return (
		f"Record order {order['name']} as paid (no card is charged)",
		lambda key: _check(execute(MARK_PAID, {"input": {"id": order["id"]}})),
	)


def _hold_order(execute, params):
	order = _order(execute, params)
	ids = [f["id"] for f in order["fulfillmentOrders"]["nodes"] if f["status"] == "OPEN"]
	if len(ids) != 1:
		raise ActionError(f"Order {order['name']} has {len(ids)} shipments waiting; hold it in Shopify.")
	hold = {"reason": "OTHER", "reasonNotes": str(params.get("reason") or "Held by the seller")}
	return (
		f"Hold shipping of order {order['name']}: {hold['reasonNotes']}",
		lambda key: _check(execute(HOLD, {"id": ids[0], "fulfillmentHold": hold})),
	)


def _release_hold(execute, params):
	order = _order(execute, params)
	ids = [f["id"] for f in order["fulfillmentOrders"]["nodes"] if f["status"] == "ON_HOLD"]
	if len(ids) != 1:
		raise ActionError(f"Order {order['name']} has {len(ids)} held shipments.")
	return (
		f"Release the shipping hold on order {order['name']}",
		lambda key: _check(execute(RELEASE, {"id": ids[0]})),
	)


def _create_return(execute, params):
	order = _order(execute, params)
	sku = _need(params, "sku")
	quantity = _number(params, "quantity", int)
	nodes = execute(RETURNABLE, {"orderId": order["id"]})["returnableFulfillments"]["nodes"]
	lines = [
		line
		for node in nodes
		for line in node["returnableFulfillmentLineItems"]["nodes"]
		if (line["fulfillmentLineItem"]["lineItem"]["sku"] or "").lower() == sku.lower()
	]
	if not lines or not 0 < quantity <= lines[0]["quantity"]:
		have = lines[0]["quantity"] if lines else 0
		raise ActionError(f"Order {order['name']} has {have} of SKU {sku} that can be returned.")
	request = {
		"orderId": order["id"],
		"returnLineItems": [
			{"fulfillmentLineItemId": lines[0]["fulfillmentLineItem"]["id"], "quantity": quantity}
		],
	}
	return (
		f"Open a return on order {order['name']}: {quantity} x {sku} (no refund is made)",
		lambda key: _check(execute(RETURN, {"returnInput": request})),
	)


ACTIONS = {
	"update_product": _update_product,
	"set_price": _set_price,
	"set_stock": _set_stock,
	"fulfil_order": _fulfil_order,
	"update_tracking": _update_tracking,
	"cancel_order": _cancel_order,
	"refund_order": _refund_order,
	"create_product": _create_product,
	"add_to_collection": _add_to_collection,
	"create_discount": _create_discount,
	"create_draft_order": _draft_order,
	"tag_order": _tag_order,
	"tag_customer": _tag_customer,
	"set_order_note": _order_note,
	"mark_paid": _mark_paid,
	"hold_order": _hold_order,
	"release_hold": _release_hold,
	"create_return": _create_return,
}


def _executor(connection):
	from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient

	return ShopifyGraphQLClient(connection).execute


def plan(connection, kind, params):
	"""The sentence the user confirms. Reads only."""
	return plan_with(_executor(connection), kind, params)


def run(connection, kind, params, key, summary):
	"""Perform a confirmed change. `key` is unique to that change, so Shopify can drop a repeat."""
	run_with(_executor(connection), kind, params, key, summary)


def plan_with(execute, kind, params):
	return _build(execute, kind, params)[0]


def run_with(execute, kind, params, key, summary):
	"""Refused if the store no longer matches what was confirmed."""
	now, apply = _build(execute, kind, params)
	if now != summary:
		raise ActionError("The store changed since this was proposed. Ask again.")
	apply(key)


def _build(execute, kind, params):
	if kind not in ACTIONS:
		raise ActionError(f"Unknown change '{kind}'. One of: {', '.join(sorted(ACTIONS))}.")
	return ACTIONS[kind](execute, params or {})
