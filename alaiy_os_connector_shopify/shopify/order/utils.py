"""
Small shared order helpers -- moved verbatim from order_sync.py and
order_push.py, unchanged.
"""

import contextlib

import frappe
from frappe.utils import flt

from alaiy_os_connector_shopify.shopify.product import listing as listing_resolver


@contextlib.contextmanager
def _as_administrator():
    """
    handle_webhook is allow_guest=True, so frappe.session.user is "Guest"
    for the whole request AND the background job it enqueues (RQ workers
    inherit the enqueuing request's user). make_delivery_note()'s internal
    get_mapped_doc() checks create-permission on the mapped doc BEFORE we
    ever get a chance to set ignore_permissions on it -- Guest fails that
    check outright, unlike a plain doc.insert() where our own
    flags.ignore_permissions actually takes effect. Elevate just for this
    one call, then restore -- RQ workers reuse the same process across
    multiple jobs, so leaving this elevated would leak into unrelated ones.

    Restores sid and session data too, not just the user. frappe.set_user does
    more than change who you are:

        local.session.user = username
        local.session.sid  = username      # the real sid is gone
        local.session.data = _dict()       # session data wiped

    so set_user(original_user) does not put a session back -- sid is left as
    the literal user name rather than the real session id, and the data empty.
    For a Guest webhook that costs nothing, since there is no session worth
    keeping. But these helpers also run inside a real signed-in request
    whenever a user submits a Delivery Note from a storefront portal, and there
    it signed that user out mid-task: the work committed, then the next request
    arrived as Guest. Nothing raises, which is why it reads as a cookie or
    cache problem rather than a permission one.
    """
    session = frappe.session
    original_user = session.user
    original_sid = session.sid
    original_data = session.data
    frappe.set_user("Administrator")
    try:
        yield
    finally:
        # set_user first so role and permission caches rebuild for the real
        # user, then restore the two fields it overwrites.
        frappe.set_user(original_user)
        session.sid = original_sid
        session.data = original_data


def _format_risk_detail(assessments: list) -> str:
    """
    Flatten Shopify's per-provider risk assessments into the one Small Text
    field that shows on the Sales Order. Each provider gets a line, with the
    facts it based the call on indented beneath it, so whoever is deciding
    whether to ship can see WHY it was flagged rather than just the level.
    """
    lines = []
    for a in assessments:
        provider = a.get("provider") or "Shopify"
        lines.append(f"{a.get('risk_level') or 'UNKNOWN'} -- {provider}")
        for fact in (a.get("facts") or []):
            desc = (fact.get("description") or "").strip()
            if not desc:
                continue
            sentiment = (fact.get("sentiment") or "").upper()
            lines.append(f"  [{sentiment}] {desc}" if sentiment else f"  {desc}")
    return "\n".join(lines)


# PENDING means "not assessed yet", not a severity, so it ranks below every real
# verdict -- an order with one PENDING and one HIGH is HIGH. It still beats "" so a
# wholly-unassessed order reads as PENDING rather than blank, which would look like a
# clean order that had been checked.
_RISK_ORDER = {"PENDING": 0, "NONE": 1, "LOW": 2, "MEDIUM": 3, "HIGH": 4}


def _risk_from_node(risk) -> dict:
    """The three risk values of an order from Shopify's `risk` block.

    Shopify grades an order per fraud provider AND gives its own aggregate
    recommendation. Both are kept: the worst single assessment wins for the level,
    because one provider calling an order HIGH is the whole point of the flag even
    when another says LOW. Used by the pull and by the poll that fills in a verdict
    on an order a webhook created.
    """
    risk = risk or {}
    assessments = []
    for a in (risk.get("assessments") or []):
        assessments.append({
            "risk_level": (a.get("riskLevel") or "").upper(),
            "provider": ((a.get("provider") or {}).get("title") or ""),
            "facts": [{
                "description": f.get("description"),
                "sentiment": f.get("sentiment"),
            } for f in (a.get("facts") or [])],
        })
    level = ""
    for a in assessments:
        if _RISK_ORDER.get(a["risk_level"], -1) > _RISK_ORDER.get(level, -1):
            level = a["risk_level"]
    return {
        "risk_level": level,
        # Shopify's own aggregate call: ACCEPT / INVESTIGATE / CANCEL / NONE.
        "risk_recommendation": (risk.get("recommendation") or "").upper(),
        "risk_assessments": assessments,
    }


def _money(money_set) -> str:
    """Pull the shop-currency amount out of a GraphQL MoneyBag, or "0"."""
    return ((money_set or {}).get("shopMoney") or {}).get("amount") or "0"


def _order_node_to_rest_shape(node: dict) -> dict:
    """
    Reshape a GraphQL order node into the same REST-style dict that
    _upsert_order/_cancel_order/_resolve_item_code already consume.
    Webhook payloads are still REST-shaped JSON regardless of the GraphQL
    mutation used to register the subscription (Shopify sends the classic
    resource representation to webhook endpoints either way) -- keeping one
    shared internal shape means the webhook and pull code paths below don't
    need to diverge.
    """
    customer = node.get("customer") or {}
    tax_lines = []
    for tl in (node.get("taxLines") or []):
        amount = ((tl.get("priceSet") or {}).get("shopMoney") or {}).get("amount")
        tax_lines.append({
            "title": tl.get("title") or "Tax",
            "rate": tl.get("rate"),
            "price": amount,
        })
    line_items = []
    for li in (node.get("lineItems") or {}).get("nodes", []):
        variant = li.get("variant") or {}
        money = (li.get("originalUnitPriceSet") or {}).get("shopMoney") or {}
        discounted = (li.get("discountedUnitPriceSet") or {}).get("shopMoney") or {}
        discounted_total = (li.get("discountedTotalSet") or {}).get("shopMoney") or {}
        product = li.get("product") or {}
        original_total = (li.get("originalTotalSet") or {}).get("shopMoney") or {}
        item = {
            "id": li.get("id"),
            "sku": li.get("sku"),
            "title": li.get("title"),
            "name": li.get("name"),
            "quantity": li.get("quantity"),
            "variant_id": variant.get("legacyResourceId"),
            "variant_gid": variant.get("id"),
            "variant_title": variant.get("title"),
            "variant_sku": variant.get("sku"),
            "barcode": variant.get("barcode"),
            "vendor": li.get("vendor"),
            "discount_allocations": _discount_allocations(li),
            # Outlives the variant, and stays fetchable by id after the
            # product is archived -- the only identifier left on a line whose
            # variant Shopify has deleted.
            "product_id": product.get("legacyResourceId"),
            "product_gid": product.get("id"),
            "product_title": product.get("title"),
            "product_handle": product.get("handle"),
            "product_vendor": product.get("vendor"),
            "product_type": product.get("productType"),
            "product_status": (product.get("status") or "").lower(),
            "price": money.get("amount"),
            "discounted_price": discounted.get("amount"),
            "original_total": original_total.get("amount"),
            "discounted_total": discounted_total.get("amount"),
        }
        # Matches the webhook payload's own key, so _line_item_qty reads one
        # field whichever source the order came from. Only set when Shopify
        # actually returned it -- the helper falls back to "quantity" on
        # absence, and a None here would read as a removed line.
        if li.get("currentQuantity") is not None:
            item["current_quantity"] = li.get("currentQuantity")
        line_items.append(item)
    def _addr(a):
        if not a:
            return None
        # GraphQL address fields already match the REST webhook shape 1:1.
        out = {k: a.get(k) for k in
               ("name", "company", "address1", "address2", "city", "province",
                "country", "zip", "phone")}
        # The REST webhook spells these snake_case, so normalise to that --
        # a carrier needs the code, not the display name.
        out["first_name"] = a.get("firstName")
        out["last_name"] = a.get("lastName")
        out["province_code"] = a.get("provinceCode")
        out["country_code"] = a.get("countryCodeV2")
        return out

    ship_line = node.get("shippingLine") or {}
    shipping_lines = []
    if ship_line:
        amt = ((ship_line.get("originalPriceSet") or {}).get("shopMoney") or {}).get("amount")
        shipping_lines.append({"title": ship_line.get("title") or "Shipping", "price": amt})

    # Reshaped to the REST webhook's own fulfillments shape so the delivery
    # sync path doesn't have to care which source it came from. Now also
    # carries line_items (from fulfillmentLineItems) -- confirmed live that
    # an order shipped in more than one real Shopify fulfillment was being
    # collapsed into a single local Delivery Note by the full-order
    # fallback below, because this reshape used to drop per-fulfillment
    # line items entirely (a pull-only order never had them to route
    # through _sync_fulfillments). With line_items present, _upsert_order
    # can route these into _sync_fulfillments just like a webhook payload,
    # creating one Delivery Note per real fulfillment instead of one per
    # order.
    fulfillments = []
    for f in (node.get("fulfillments") or []):
        tracking = f.get("trackingInfo") or []
        first = tracking[0] if tracking else {}
        fulfillment_line_items = []
        for fli_node in ((f.get("fulfillmentLineItems") or {}).get("nodes") or []):
            li = fli_node.get("lineItem") or {}
            variant = li.get("variant") or {}
            fulfillment_line_items.append({
                "sku": li.get("sku"),
                "title": li.get("title"),
                "quantity": fli_node.get("quantity"),
                "variant_id": variant.get("legacyResourceId"),
            })
        fulfillments.append({
            "id": f.get("legacyResourceId"),
            "display_status": (f.get("displayStatus") or "").upper(),
            # Named location_id to match the REST webhook payload this shape
            # mirrors, so the delivery path reads one field either way. Without
            # it a pulled order carried no shipping location at all, and every
            # sold-out item on it stayed unattributed to any supplier.
            "location_id": ((f.get("location") or {}).get("legacyResourceId") or ""),
            "tracking_number": ",".join(t.get("number") or "" for t in tracking).strip(","),
            "tracking_company": first.get("company") or "",
            "tracking_url": ",".join(t.get("url") or "" for t in tracking).strip(","),
            "line_items": fulfillment_line_items,
        })

    risk = _risk_from_node(node.get("risk"))

    return {
        "id": node.get("legacyResourceId"),
        "gid": node.get("id"),
        "name": node.get("name"),
        "confirmation_number": node.get("confirmationNumber") or "",
        "test": bool(node.get("test")),
        "risk_level": risk["risk_level"],
        "risk_recommendation": risk["risk_recommendation"],
        "risk_assessments": risk["risk_assessments"],
        "customer": {
            "id": customer.get("legacyResourceId"),
            "gid": customer.get("id"),
            "first_name": customer.get("firstName"),
            "last_name": customer.get("lastName"),
            "display_name": customer.get("displayName"),
            # Customer.email/.phone are deprecated on 2026-07; these come off
            # defaultEmailAddress/defaultPhoneNumber but keep the old key
            # names, which is what the webhook payload and every consumer
            # downstream already read.
            "email": ((customer.get("defaultEmailAddress") or {}).get("emailAddress")
                      or customer.get("email")),
            "phone": ((customer.get("defaultPhoneNumber") or {}).get("phoneNumber")
                      or customer.get("phone")),
            "orders_count": customer.get("numberOfOrders"),
            "created_at": customer.get("createdAt"),
            "updated_at": customer.get("updatedAt"),
            "tags": customer.get("tags") or [],
            "default_address": _addr(customer.get("defaultAddress")),
        } if customer.get("legacyResourceId") else {},
        "line_items": line_items,
        "tax_lines": tax_lines,
        "taxes_included": bool(node.get("taxesIncluded")),
        "shipping_address": _addr(node.get("shippingAddress")),
        "billing_address": _addr(node.get("billingAddress")),
        "shipping_lines": shipping_lines,
        "fulfillments": fulfillments,
        "total_discounts": ((node.get("totalDiscountsSet") or {}).get("shopMoney") or {}).get("amount") or "0",
        # Post-edit, post-refund totals. Keyed to the REST webhook's own
        # names (current_total_price et al) so both sources read alike.
        "current_total_price": _money(node.get("currentTotalPriceSet")),
        "current_subtotal_price": _money(node.get("currentSubtotalPriceSet")),
        "current_total_tax": _money(node.get("currentTotalTaxSet")),
        "current_total_discounts": _money(node.get("currentTotalDiscountsSet")),
        "total_shipping_price": _money(node.get("totalShippingPriceSet")),
        # The buyer's own currency, when it differs from the shop's.
        "presentment_total_price": (
            ((node.get("currentTotalPriceSet") or {}).get("presentmentMoney") or {}).get("amount") or ""),
        "presentment_currency": (
            ((node.get("currentTotalPriceSet") or {}).get("presentmentMoney") or {}).get("currencyCode") or ""),
        "discount_codes": node.get("discountCodes") or [],
        "currency": node.get("currencyCode") or "",
        "note": node.get("note") or "",
        "tags": node.get("tags") or [],
        "email": node.get("email") or "",
        "phone": node.get("phone") or "",
        "created_at": node.get("createdAt") or "",
        "updated_at": node.get("updatedAt") or "",
        "processed_at": node.get("processedAt") or "",
        "closed_at": node.get("closedAt") or "",
        "cancelled_at": node.get("cancelledAt") or "",
        "cancel_reason": (node.get("cancelReason") or "").lower(),
        "financial_status": (node.get("displayFinancialStatus") or "").lower(),
        "fulfillment_status": (node.get("displayFulfillmentStatus") or "").lower(),
        "payment_fee": _payment_fee(node),
    }


def _payment_fee(node: dict):
    """What the gateway charged to take the money on this order.

    Summed across SUCCESSful SALE and CAPTURE transactions only. A refund
    carries its own fee entry and including it would net the charge back
    out, reporting a fee of nearly nothing on a refunded order -- the money
    the processor kept is the figure worth having. A pending or failed
    transaction has not been charged for at all.

    Returns None rather than 0 when nothing reported a fee. Most
    third-party gateways report none through this field, and a 0 would
    read as "this order cost nothing to process" when the truth is that we
    do not know.
    """
    total = 0.0
    seen = False
    for txn in (node.get("transactions") or []):
        if (txn.get("status") or "").upper() != "SUCCESS":
            continue
        if (txn.get("kind") or "").upper() not in ("SALE", "CAPTURE"):
            continue
        for fee in (txn.get("fees") or []):
            amount = (fee.get("amount") or {}).get("amount")
            if amount in (None, ""):
                continue
            total += flt(amount)
            seen = True
    return total if seen else None


def _discount_allocations(li: dict) -> list:
    """Which discounts reduced this line, and by how much.

    Shape matched to the REST webhook's own discount_allocations so a pulled
    order and a webhook order carry the same thing -- the GraphQL side nests
    the money and names the code on a union, the webhook side is flat.

    Amount is not used to recompute the price: discountedUnitPriceSet
    already carries the post-discount figure and is what the line is
    written from. This is attribution -- which code, worth how much -- for
    reporting that has to tell one code from another on the same order.
    """
    out = []
    for alloc in (li.get("discountAllocations") or []):
        money = (alloc.get("allocatedAmountSet") or {}).get("shopMoney") or {}
        application = alloc.get("discountApplication") or {}
        out.append({
            # code for a discount code, title for an automatic or manual one.
            # Shopify guarantees one or the other, never both.
            "code": application.get("code") or application.get("title") or "",
            "amount": flt(money.get("amount") or 0),
        })
    return out


def _line_item_qty(li: dict) -> float:
    """
    Shopify webhook line items carry BOTH "quantity" (the order's original,
    pre-edit quantity) and "current_quantity" (the true post-edit quantity --
    0 if the line was removed via Order Editing). "quantity" never changes
    once the order is placed, even after an edit removes the line entirely --
    confirmed live: an edited order still showed "quantity": 1 on a line the
    merchant had just deleted, only "current_quantity": 0 revealed the
    removal. Reading "quantity" alone meant edits that removed items were
    silently invisible to line-item reconciliation. Both sources now carry
    it -- the webhook natively, the pull query via currentQuantity -- but an
    older cached payload may not, so fall back to "quantity" when absent.
    """
    if "current_quantity" in li:
        return flt(li.get("current_quantity", 0))
    return flt(li.get("quantity", 1))


def _resolve_item_code(line_item, connection=None):
    sku = (line_item.get("sku") or "").strip()
    if sku and frappe.db.exists("Item", sku):
        return sku

    variant_id = str(line_item.get("variant_id") or "")
    if variant_id:
        # Listing Variant's copy first (owning row), Item as fallback --
        # same helper already used elsewhere for this exact reverse lookup.
        by_variant = listing_resolver.item_by_variant_id(variant_id, connection)
        if by_variant:
            return by_variant

    title = (line_item.get("title") or "").strip()
    if title and frappe.db.exists("Item", title):
        return title

    # Nothing matched. Before giving up and letting the caller fall back to
    # the shared "Shopify Custom Item" placeholder, try importing the product
    # this line actually refers to.
    #
    # The catalogue import only takes the statuses the site asked for --
    # Active, typically -- but an order can reference a product that was
    # ARCHIVED or set to DRAFT after it sold. That is ordinary retail
    # behaviour for one-of-a-kind stock. Confirmed live: real single-unit lines
    # (a Roberto Coin earring, a Rapport London box) collapsed onto the
    # placeholder, which left the order with no supplier to pay, no cost, and
    # a fulfillment that could not be mapped to any line.
    #
    # An order referencing a product is proof it was real, so the status
    # filter does not apply here the way it does to a bulk sweep -- this
    # fetches exactly one product, only when an order needs it.
    product_id = str(line_item.get("product_id") or "")
    if variant_id or sku or product_id:
        imported = _import_product_for_order_line(variant_id, sku, product_id, connection)
        if imported:
            return imported

    return None


def _import_product_for_order_line(variant_id: str, sku: str = None, product_id: str = None, connection=None):
    """Import the single product this order line refers to, whatever its status.

    Found by variant id, or by SKU when the line carries no variant id --
    Shopify returns a null variant once the variant has been deleted, which is
    ordinary for one-of-a-kind stock that has sold. Without the SKU path such a
    line resolved to nothing, collapsed onto the shared placeholder item, and
    took its fulfillment with it: no supplier, no cost, and a shipment that
    could not be mapped back to any line.

    Returns the resolved item_code, or None. Never raises: an order import
    must not fail because a product fetch did.

    The product keeps whatever status Shopify reports it at. It is NOT
    disabled: Item.disabled makes ERPNext refuse the item on the very Sales
    Order this import exists to build (plain frappe.throw, no flag to skip),
    so disabling here breaks the order it was called to rescue. A non-Active
    product is held out of selling by sh_shopify_status, which the importer
    already writes and which the portal already filters on.
    """
    try:
        from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
        from alaiy_os_connector_shopify.shopify.product import importer
        from alaiy_os_connector_shopify.shopify.product.queries import _PRODUCTS_QUERY

        client = ShopifyGraphQLClient(connection)
        # The order line names its product outright. Preferred over both
        # lookups below because it is the only one that reaches an ARCHIVED
        # product: confirmed live, every form of sku: query returns nothing
        # for one, on products and productVariants alike, while fetching the
        # same product by id succeeds.
        product_id = str(product_id or "")
        if not product_id and variant_id:
            found = client.execute(
                """query($id: ID!){ productVariant(id:$id){ product{ legacyResourceId } } }""",
                {"id": f"gid://shopify/ProductVariant/{variant_id}"},
            )
            product_id = str(
                (((found or {}).get("productVariant") or {}).get("product") or {}).get("legacyResourceId") or ""
            )

        if not product_id and sku:
            # Shopify's own product search. Quoted because a real SKU can carry
            # spaces and punctuation that would otherwise split the query.
            escaped = sku.replace("\\", "").replace('"', "")
            by_sku = client.execute(
                """query($q: String!){ products(first: 2, query: $q){
                     nodes{ legacyResourceId } } }""",
                {"q": f'sku:"{escaped}"'},
            )
            nodes = ((by_sku or {}).get("products") or {}).get("nodes") or []
            # Exactly one, or it is not an identification. A SKU shared by two
            # products cannot say which one this line sold.
            if len(nodes) == 1:
                product_id = str(nodes[0].get("legacyResourceId") or "")

        if not product_id:
            return None

        product_variants = []
        # $first: 1, not the bulk import's default of 50 -- query:
        # "id:<product_id>" can only ever match the one product with that
        # id. Confirmed live: at the default 50, _PRODUCTS_QUERY's cost is
        # charged per the DECLARED page size, not the actual match count, so
        # this single-product rescue exceeded Shopify's 1000-point
        # single-query limit (measured 1066) every time, regardless of the
        # `first` value passed here -- the query itself hardcoded 50 in its
        # text until $first became a real GraphQL variable (default 50, so
        # the bulk import's own calls are unaffected).
        for page in client.execute_paginated(
                _PRODUCTS_QUERY, {"first": 1, "query": f"id:{product_id}"}, ["products"]):
            for node in page:
                if str(node.get("legacyResourceId")) != product_id:
                    continue
                # Bypasses _import_product's status gate deliberately: that
                # gate exists to keep a bulk sweep from dragging in dead
                # products, which is a different question from an order
                # needing the one product it actually sold.
                importer._import_product_inner(node, connection)
                product_variants = (node.get("variants") or {}).get("nodes") or []

        item_code = (listing_resolver.item_by_variant_id(variant_id, connection) if variant_id else None)
        if not item_code and sku and frappe.db.exists("Item", sku):
            item_code = sku

        if not item_code:
            # The order line's SKU is the SKU AS IT WAS WHEN IT SOLD, and a
            # merchant is free to change it afterwards -- confirmed live: a
            # line carrying 202445 belongs to a product whose variant now
            # reads 551454, so the import above reported "already imported,
            # unchanged" while the lookup by the line's own SKU found nothing
            # and the line still collapsed onto the placeholder.
            #
            # Ask the product what its variants are today instead. One
            # variant is unambiguous; several are not, since nothing on the
            # line says which of them it sold once the variant id is gone.
            if len(product_variants) == 1:
                only = product_variants[0]
                item_code = (
                    listing_resolver.item_by_variant_id(str(only.get("legacyResourceId") or ""), connection)
                    or (only.get("sku") if frappe.db.exists("Item", only.get("sku")) else None)
                )
        if item_code:
            # Routine, not a failure: importing history for a catalogue that
            # archives what it sells means most order lines take this path. It
            # went to the Error Log, which on a real backfill buries every
            # genuine failure under thousands of successes.
            frappe.logger("shopify").info(
                f"imported out-of-catalogue product for an order line: "
                f"variant {variant_id} sku {sku} -> product {product_id} -> Item {item_code}"
            )
        return item_code
    except Exception:
        frappe.log_error(
            title=f"Shopify: could not import product for order line variant {variant_id}",
            message=frappe.get_traceback(),
        )
        return None


def _to_gid(shopify_order_id: str) -> str:
    return f"gid://shopify/Order/{shopify_order_id}"
