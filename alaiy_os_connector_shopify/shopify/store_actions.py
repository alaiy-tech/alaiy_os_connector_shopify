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
 id sku price inventoryItem { id tracked inventoryLevels(first: 20) { nodes { location { id name }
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


RETURN_REASONS = """query Reasons { returnReasonDefinitions(first: 100) { nodes { id handle deleted } } }"""


ORDER_LINES = """query OrderLines($id: ID!) { order(id: $id) { lineItems(first: 100) { nodes {
 sku currentQuantity } } } }"""

EDIT_BEGIN = """mutation EditBegin($id: ID!) { orderEditBegin(id: $id) { calculatedOrder { id
 lineItems(first: 100) { nodes { id sku } } } userErrors { field message } } }"""

EDIT_ADD = """mutation EditAdd($id: ID!, $variantId: ID!, $quantity: Int!) {
 orderEditAddVariant(id: $id, variantId: $variantId, quantity: $quantity, allowDuplicates: true) {
 userErrors { field message } } }"""

EDIT_QUANTITY = """mutation EditQuantity($id: ID!, $lineItemId: ID!, $quantity: Int!) {
 orderEditSetQuantity(id: $id, lineItemId: $lineItemId, quantity: $quantity, restock: true) {
 userErrors { field message } } }"""

EDIT_COMMIT = """mutation EditCommit($id: ID!, $notifyCustomer: Boolean) {
 orderEditCommit(id: $id, notifyCustomer: $notifyCustomer) { userErrors { field message } } }"""

PRODUCT_MEDIA = """mutation Media($product: ProductUpdateInput!, $media: [CreateMediaInput!]) {
 productUpdate(product: $product, media: $media) { userErrors { field message } } }"""

PUBLICATIONS = """query Publications { publications(first: 25) { nodes { id name } } }"""

PUBLISH = """mutation Publish($id: ID!, $input: [PublicationInput!]!) {
 publishablePublish(id: $id, input: $input) { userErrors { field message } } }"""

UNPUBLISH = """mutation Unpublish($id: ID!, $input: [PublicationInput!]!) {
 publishableUnpublish(id: $id, input: $input) { userErrors { field message } } }"""

LOCATIONS = """query Locations { locations(first: 50) { nodes { id name } } }"""

TRANSFER = """mutation Transfer($input: InventoryTransferCreateAsReadyToShipInput!, $key: String!) {
 inventoryTransferCreateAsReadyToShip(input: $input) @idempotent(key: $key) { userErrors { field message } } }"""

GIFT_CARD = """mutation GiftCard($input: GiftCardCreateInput!) {
 giftCardCreate(input: $input) { userErrors { field message } } }"""

PAGE_CREATE = """mutation Page($page: PageCreateInput!) {
 pageCreate(page: $page) { userErrors { field message } } }"""

MARKETS = """query Markets { markets(first: 50) { nodes { id name status } } }"""

MARKET_UPDATE = """mutation Market($id: ID!, $input: MarketUpdateInput!) {
 marketUpdate(id: $id, input: $input) { userErrors { field message } } }"""

GRANTED = """query Granted { currentAppInstallation { accessScopes { handle } } }"""

REPORT = """query Report($query: String!) { shopifyqlQuery(query: $query) {
 parseErrors tableData { columns { name } rows } } }"""

#: Permissions a store grants only when it first asks for something that needs one.
NEEDS = {
	"add_order_item": "write_order_edits",
	"set_item_quantity": "write_order_edits",
	"publish_product": "write_publications",
	"unpublish_product": "write_publications",
	"transfer_stock": "write_inventory_transfers",
	"create_gift_card": "write_gift_cards",
	"create_page": "write_online_store_pages",
	"set_market_status": "write_markets",
}


def _need(params, name):
	value = str(params.get(name) or "").strip()
	if not value:
		raise ActionError(f"'{name}' is required for this change.")
	return value


def _quoted(value):
	return '"' + value.replace("\\", "").replace('"', "") + '"'


def _variant(execute, params):
	sku = _need(params, "sku")
	# A variant with no SKU is known by its Shopify id.
	if sku.startswith("gid://shopify/ProductVariant/"):
		nodes = execute(VARIANT, {"q": f"id:{sku.rsplit('/', 1)[-1]}"})["productVariants"]["nodes"]
		nodes = [{**n, "sku": "no SKU"} for n in nodes if n["id"] == sku]
	else:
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
	if item.get("tracked") is False:
		raise ActionError("Shopify does not track stock for this product. Turn on tracking in Shopify first.")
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
	money = order["totalReceivedSet"]["shopMoney"]
	left = float(money["amount"]) - float(order["totalRefundedSet"]["shopMoney"]["amount"])
	# No amount means everything that has not been refunded yet.
	amount = left if params.get("amount") in (None, "") else _number(params, "amount", float)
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
		"variants": [{"optionValues": [option], "price": price, "sku": sku, "inventoryItem": {"tracked": True}}],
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
	# Shopify requires a reason from its own list.
	reasons = [r for r in execute(RETURN_REASONS, {})["returnReasonDefinitions"]["nodes"] if not r["deleted"]]
	if not reasons:
		raise ActionError("This store has no return reasons. Open the return in Shopify.")
	reason = next((r for r in reasons if "other" in r["handle"]), reasons[0])
	request = {
		"orderId": order["id"],
		"returnLineItems": [
			{
				"fulfillmentLineItemId": lines[0]["fulfillmentLineItem"]["id"],
				"quantity": quantity,
				"returnReasonDefinitionId": reason["id"],
				"returnReasonNote": str(params.get("reason") or "Requested by the seller"),
			}
		],
	}
	return (
		f"Open a return on order {order['name']}: {quantity} x {sku} (no refund is made)",
		lambda key: _check(execute(RETURN, {"returnInput": request})),
	)


def _quantity(params, minimum):
	quantity = _number(params, "quantity", int)
	if quantity < minimum:
		raise ActionError(f"The quantity must be at least {minimum}.")
	return quantity


def _edit_order(execute, order, change, notify):
	"""Shopify edits an order in a session: open it, stage the change, commit."""
	begun = execute(EDIT_BEGIN, {"id": order["id"]})
	_check(begun)
	calculated = begun["orderEditBegin"]["calculatedOrder"]
	change(calculated)
	_check(execute(EDIT_COMMIT, {"id": calculated["id"], "notifyCustomer": notify}))


def _add_order_item(execute, params):
	order, variant = _order(execute, params), _variant(execute, params)
	quantity = _quantity(params, 1)
	if order["cancelledAt"]:
		raise ActionError(f"Order {order['name']} is cancelled.")
	notify = bool(params.get("notify_customer", False))

	def apply(key):
		def change(calculated):
			variables = {"id": calculated["id"], "variantId": variant["id"], "quantity": quantity}
			_check(execute(EDIT_ADD, variables))

		_edit_order(execute, order, change, notify)

	note = "customer is emailed" if notify else "customer is not emailed"
	return f"Add {quantity} x {variant['product']['title']} ({variant['sku']}) to order {order['name']} ({note})", apply


def _set_item_quantity(execute, params):
	order, sku = _order(execute, params), _need(params, "sku")
	quantity = _quantity(params, 0)
	if order["cancelledAt"]:
		raise ActionError(f"Order {order['name']} is cancelled.")
	lines = execute(ORDER_LINES, {"id": order["id"]})["order"]["lineItems"]["nodes"]
	lines = [l for l in lines if (l["sku"] or "").lower() == sku.lower() and l["currentQuantity"]]
	if len(lines) != 1:
		raise ActionError(f"Order {order['name']} has {len(lines)} lines with SKU {sku}.")
	notify = bool(params.get("notify_customer", False))

	def apply(key):
		def change(calculated):
			line = next(n for n in calculated["lineItems"]["nodes"] if (n["sku"] or "").lower() == sku.lower())
			variables = {"id": calculated["id"], "lineItemId": line["id"], "quantity": quantity}
			_check(execute(EDIT_QUANTITY, variables))

		_edit_order(execute, order, change, notify)

	before = lines[0]["currentQuantity"]
	return f"Change {sku} on order {order['name']} from {before} to {quantity} (no refund or charge is made)", apply


def _add_product_image(execute, params):
	variant, url = _variant(execute, params), _need(params, "image_url")
	if not url.startswith("https://"):
		raise ActionError("Give the image as an https link.")
	product = variant["product"]
	variables = {"product": {"id": product["id"]}, "media": [{"originalSource": url, "mediaContentType": "IMAGE"}]}
	return (
		f"Add an image to {product['title']} from {url}",
		lambda key: _check(execute(PRODUCT_MEDIA, variables)),
	)


def _named(nodes, name, what):
	found = [n for n in nodes if n["name"].lower() == name.lower()]
	if len(found) != 1:
		names = ", ".join(n["name"] for n in nodes) or "none"
		raise ActionError(f"No single {what} called {name}. There is: {names}.")
	return found[0]


def _publishing(execute, params, mutation, verb):
	variant = _variant(execute, params)
	channel = _named(execute(PUBLICATIONS, {})["publications"]["nodes"], _need(params, "channel"), "sales channel")
	variables = {"id": variant["product"]["id"], "input": [{"publicationId": channel["id"]}]}
	return (
		f"{verb} {variant['product']['title']}: {channel['name']}",
		lambda key: _check(execute(mutation, variables)),
	)


def _publish_product(execute, params):
	return _publishing(execute, params, PUBLISH, "Publish")


def _unpublish_product(execute, params):
	return _publishing(execute, params, UNPUBLISH, "Unpublish")


def _transfer_stock(execute, params):
	variant, quantity = _variant(execute, params), _quantity(params, 1)
	locations = execute(LOCATIONS, {})["locations"]["nodes"]
	origin = _named(locations, _need(params, "from_location"), "location")
	target = _named(locations, _need(params, "to_location"), "location")
	if origin["id"] == target["id"]:
		raise ActionError("Choose two different locations.")
	transfer = {
		"originLocationId": origin["id"],
		"destinationLocationId": target["id"],
		"lineItems": [{"inventoryItemId": variant["inventoryItem"]["id"], "quantity": quantity}],
	}
	return (
		f"Create a transfer of {quantity} x {variant['sku']} from {origin['name']} to {target['name']} "
		"(stock arrives when the transfer is received in Shopify)",
		lambda key: _check(execute(TRANSFER, {"input": transfer, "key": key})),
	)


def _create_gift_card(execute, params):
	amount, email = _number(params, "amount", float), _need(params, "email")
	if not amount:
		raise ActionError("The amount must be above 0.")
	found = execute(CUSTOMER, {"q": f"email:{_quoted(email)}"})["customers"]["nodes"]
	if len(found) != 1:
		raise ActionError(f"No single customer with the email {email}.")
	card = {
		"initialAmount": {"amount": f"{amount:.2f}", "currencyCode": _need(params, "currency").upper()},
		"customerId": found[0]["id"],
		"recipientAttributes": {"id": found[0]["id"]},
	}
	money = card["initialAmount"]
	return (
		f"Issue a {money['amount']} {money['currencyCode']} gift card to {found[0]['displayName']} ({email}), "
		"who is emailed the card",
		lambda key: _check(execute(GIFT_CARD, {"input": card})),
	)


def _create_page(execute, params):
	page = {"title": _need(params, "title"), "body": _need(params, "body"), "isPublished": False}
	return (
		f"Create the hidden page '{page['title']}' (publish it in Shopify when ready)",
		lambda key: _check(execute(PAGE_CREATE, {"page": page})),
	)


def _set_market_status(execute, params):
	name, status = _need(params, "market"), _need(params, "status").upper()
	if status not in ("ACTIVE", "DRAFT"):
		raise ActionError("Status must be ACTIVE or DRAFT.")
	market = _named(execute(MARKETS, {})["markets"]["nodes"], name, "market")
	return (
		f"Market {market['name']}: {market['status']} to {status}",
		lambda key: _check(execute(MARKET_UPDATE, {"id": market["id"], "input": {"status": status}})),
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
	"add_order_item": _add_order_item,
	"set_item_quantity": _set_item_quantity,
	"add_product_image": _add_product_image,
	"publish_product": _publish_product,
	"unpublish_product": _unpublish_product,
	"transfer_stock": _transfer_stock,
	"create_gift_card": _create_gift_card,
	"create_page": _create_page,
	"set_market_status": _set_market_status,
}


def _executor(connection):
	from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient

	return ShopifyGraphQLClient(connection).execute


def _permission_link(connection, scope):
	import frappe

	shop = frappe.db.get_value("Shopify Connection", connection, "sh_shop_url") or ""
	store = shop.replace("https://", "").split(".")[0]
	client_id = (frappe.conf.get("shopify_oauth_client_id") or "").strip()
	return f"https://admin.shopify.com/store/{store}/oauth/install?client_id={client_id}&optional_scopes={scope}"


def require_scope(execute, scope, link):
	"""Refuse with the link that grants `scope`, when the store has not granted it yet."""
	granted = execute(GRANTED, {})["currentAppInstallation"]["accessScopes"]
	if scope not in {s["handle"] for s in granted}:
		raise ActionError(f"This needs one more permission. Allow it here, then ask again: {link()}")


def plan(connection, kind, params):
	"""The sentence the user confirms. Reads only."""
	execute = _executor(connection)
	if kind in NEEDS:
		require_scope(execute, NEEDS[kind], lambda: _permission_link(connection, NEEDS[kind]))
	return plan_with(execute, kind, params)


def report(connection, query):
	"""Store analytics for a ShopifyQL query. Reads only."""
	execute = _executor(connection)
	require_scope(execute, "read_reports", lambda: _permission_link(connection, "read_reports"))
	answer = execute(REPORT, {"query": query})["shopifyqlQuery"]
	if answer["parseErrors"]:
		raise ActionError("The report query is not valid: " + "; ".join(answer["parseErrors"]))
	return answer["tableData"]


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
