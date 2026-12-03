"""
Shopify product metafields: full fetch on import (every namespace, every
page), stored on the Shopify Product Listing's own child table, pushed
back in full on export via metafieldsSet.

Metafields are marketplace-specific product data, so they live on the
Listing, never on the Item.
"""

import frappe

from alaiy_os_connector_shopify.api import require_access

from alaiy_os_connector_shopify.shopify.product.queries import (
    _PRODUCT_METAFIELDS_PAGE_QUERY, _METAFIELDS_SET_MUTATION,
)

from alaiy_os_connector_shopify import connections


def fetch_all_metafields_for_product(product_gid: str, client) -> list:
    """Every metafield for a product, fetched fresh (no bulk-query inline
    data available) -- for standalone backfill/refresh, not the import path."""
    nodes = []
    after = None
    has_next = True
    while has_next:
        data = client.execute(_PRODUCT_METAFIELDS_PAGE_QUERY, {"id": product_gid, "after": after})
        page = (data.get("product") or {}).get("metafields") or {}
        nodes.extend(page.get("nodes") or [])
        page_info = page.get("pageInfo") or {}
        has_next = page_info.get("hasNextPage")
        after = page_info.get("endCursor")
    return nodes


def all_metafields_of(product_node: dict, client, product_gid: str = None) -> list:
    """
    Every metafield for a product node from _PRODUCTS_QUERY, following
    pagination past the inline first-250 page if the product genuinely has
    more (rare, but "whatever is there" means don't silently cap it).
    """
    mf = product_node.get("metafields") or {}
    nodes = list(mf.get("nodes") or [])
    page_info = mf.get("pageInfo") or {}

    gid = product_gid or product_node.get("id")
    while page_info.get("hasNextPage") and gid:
        data = client.execute(_PRODUCT_METAFIELDS_PAGE_QUERY, {
            "id": gid, "after": page_info.get("endCursor"),
        })
        page = ((data.get("product") or {}).get("metafields") or {})
        nodes.extend(page.get("nodes") or [])
        page_info = page.get("pageInfo") or {}

    return nodes


def _attribute_namespace():
    from alaiy_os_connector_shopify.listing.handlers import ATTRIBUTE_NAMESPACE
    return ATTRIBUTE_NAMESPACE


def sync_listing_metafields(listing, metafield_nodes: list):
    """
    Replace the Listing's metafields child table with the current Shopify
    state -- full replace, not merge, since Shopify is the source of truth
    for what metafields currently exist (a deleted-on-Shopify metafield
    should disappear here too, not linger as a stale row).

    An attribute's Shopify key can differ from its own (see matrix.shopify_key),
    so the table always holds the attribute's key and the translation happens
    only at this boundary and in build_metafields_input. An undefined metafield
    that happens to carry an attribute's own key is skipped: it is a leftover
    from before the keys were translated, and keeping it would put two rows on
    one attribute.
    """
    if metafield_nodes is None:
        return
    from alaiy_os_connector_shopify.listing import matrix

    namespace = _attribute_namespace()
    translated = set((matrix.load() or {}).get("shopify_metafield_keys", {}))
    listing.set("metafields", [])
    for node in metafield_nodes:
        if not node.get("namespace") or not node.get("key"):
            continue
        key = node["key"]
        if node["namespace"] == namespace:
            if key in translated and matrix.shopify_key(key) != key:
                continue
            key = matrix.attribute_key(key)
        listing.append("metafields", {
            "namespace": node["namespace"],
            "key": key,
            "type": node.get("type") or "",
            "value": node.get("value") or "",
        })


def build_metafields_input(listing, product_gid: str) -> list:
    """metafieldsSet input rows for every row on the Listing's own table --
    full push, same "whatever is there" completeness as the import side.

    Rows with a blank value are skipped: metafieldsSet rejects a blank
    value with "Value can't be blank.", and since a single call carries a
    whole batch of rows, one blank-value row would fail every other row in
    its batch along with it (confirmed live -- 27 otherwise-valid
    metafields on a product silently stopped updating because 2 rows in
    the same batch had gone blank upstream)."""
    from alaiy_os_connector_shopify.listing import matrix

    namespace = _attribute_namespace()
    translated = set((matrix.load() or {}).get("shopify_metafield_keys", {}))
    by_target = {}
    for row in (listing.metafields or []):
        if not (row.namespace and row.key and row.value):
            continue
        key = matrix.shopify_key(row.key) if row.namespace == namespace else row.key
        # A row already stored under the Shopify key (imported before keys were
        # translated) and the attribute's own row would both target one metafield,
        # and one repeated target fails the whole batch. The attribute's own row wins.
        if (row.namespace, key) in by_target and row.key not in translated:
            continue
        by_target[(row.namespace, key)] = {
            "ownerId": product_gid,
            "namespace": row.namespace,
            "key": key,
            "type": row.type or "single_line_text_field",
            "value": row.value,
        }
    return list(by_target.values())


_METAFIELDS_SET_BATCH_LIMIT = 25  # Shopify's own cap on metafieldsSet's input array


def push_listing_metafields(listing, product_gid: str, client):
    """Best-effort: logs and returns rather than failing the whole product
    push over a metafield issue. Batched at Shopify's own 25-metafield-per-call
    limit -- a product with more than 25 metafields (common once tags, SEO
    apps, and flash-sale fields all land on the same Listing) would otherwise
    have its ENTIRE push rejected with "Exceeded the maximum metafields input
    limit of 25", including metafields that had nothing to do with whatever
    change triggered this call."""
    rows = build_metafields_input(listing, product_gid)
    if not rows:
        return
    for i in range(0, len(rows), _METAFIELDS_SET_BATCH_LIMIT):
        batch = rows[i:i + _METAFIELDS_SET_BATCH_LIMIT]
        try:
            data = client.execute(_METAFIELDS_SET_MUTATION, {"metafields": batch})
            errors = (data.get("metafieldsSet") or {}).get("userErrors") or []
            if errors:
                frappe.log_error(
                    title=f"Shopify: metafieldsSet userErrors for {listing.item}",
                    message=str(errors),
                )
        except Exception:
            frappe.log_error(
                title=f"Shopify: failed to push metafields for {listing.item}",
                message=frappe.get_traceback(),
            )


@frappe.whitelist()
def backfill_all_product_metafields(connection=None):
    """
    One-time-run tool: fetch metafields for every product already linked to
    a Shopify Product Listing, without re-running the full product import
    (which would re-diff every Item's content for no reason -- this only
    needs the metafields, nothing else on the product has changed). Not
    wired into patches.txt -- unlike a pure-DB patch, this makes one live
    Shopify API call per product, which could run long and would otherwise
    block a routine bench migrate. Run manually via bench execute instead.

    `connection` scopes the run to one store's Listings; unset falls back to
    the single enabled store, matching this tool's original single-store
    behaviour.
    """
    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
    from alaiy_os_connector_shopify.shopify.scoping import owned_by

    settings = connections.resolve(connection) if connection else connections.require_enabled()
    require_access(settings.name, "write")

    listings = frappe.get_all(
        "Shopify Product Listing",
        filters=owned_by("Shopify Product Listing", settings.name,
                         {"sh_shopify_product_id": ["is", "set"]}),
        fields=["name", "sh_shopify_product_id"],
    )
    if not listings:
        return {"done": 0, "failed": 0}

    client = ShopifyGraphQLClient(settings)
    done = failed = 0
    for row in listings:
        try:
            listing = frappe.get_doc("Shopify Product Listing", row.name)
            product_gid = f"gid://shopify/Product/{row.sh_shopify_product_id}"
            nodes = fetch_all_metafields_for_product(product_gid, client)
            sync_listing_metafields(listing, nodes)
            listing.flags.from_shopify_sync = True
            listing.flags.ignore_permissions = True
            listing.save()
            done += 1
        except Exception:
            failed += 1
            frappe.log_error(
                title=f"Shopify: metafields backfill failed for {row.name}",
                message=frappe.get_traceback(),
            )
        if done % 50 == 0:
            frappe.db.commit()

    frappe.db.commit()
    result = {"done": done, "failed": failed}
    frappe.logger().info(f"Product metafields backfill: {result}")
    return result
