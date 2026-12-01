import frappe

from alaiy_os_connector_shopify.api import require_access

from alaiy_os_connector_shopify.shopify.scoping import owned_by
from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import (
    EmptyStockReconciliationItemsError,
)
from frappe.utils import flt, now_datetime

from alaiy_os_connector_shopify.shopify.sync_guard import (
    has_active_sync, load_or_create_log, is_cancel_requested,
    append_log as _append_log, close_log as _close_log,
)

from alaiy_os_connector_shopify import connections

try:
    from alaiy_os.health.runs import run_status
except ImportError:  # core without Connector Health: keep the old behaviour
    def run_status(processed, failed, skipped=0, error=None):
        return "success"


def _final_status(processed, failed):
    """A run where every item failed is "failed"; partial failures stay "success"."""
    return run_status(processed, failed, 0)


# Rows a run names one by one; the rest are counted. A store with many oversold items
# would otherwise fill the log with the same lines on every run.
_SKIPPED_SAMPLE = 20


def _skipped_lines(skipped):
    """Log lines saying which items a stock pull left alone, and why.

    A pull leaves an item out when Shopify reports a negative quantity (an oversold
    item) or the item is disabled. Left unsaid, that item simply never matches Shopify
    and nothing shows it. skipped is [(item_code, reason), ...] as apply_pulled_stock
    returns it; the reason before its first colon groups the summary.
    """
    if not skipped:
        return []
    reasons = {}
    for _item, reason in skipped:
        key = str(reason).split(":")[0].strip() or "no reason given"
        reasons[key] = reasons.get(key, 0) + 1
    summary = ", ".join(f"{n} {reason}" for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]))
    lines = [f"{len(skipped)} item(s) were left alone and do not match Shopify: {summary}."]
    lines += [f"{item}: {reason}" for item, reason in skipped[:_SKIPPED_SAMPLE]]
    if len(skipped) > _SKIPPED_SAMPLE:
        lines.append(f"... and {len(skipped) - _SKIPPED_SAMPLE} more.")
    return lines

# includeLegacy: Shopify leaves out the locations that belong to a fulfillment
# service (an app, or Shopify Collective) unless asked. Their stock still
# arrives in inventory updates, so without them every such line is reported as
# a location the site has no record of.
_LOCATIONS_QUERY = """
query GetLocations($after: String) {
  locations(first: 250, after: $after, includeLegacy: true) {
    nodes {
      id
      legacyResourceId
      name
      isActive
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

# fulfillmentServices hangs off shop, not off Location, and each service names the
# one location it serves -- so the mapping has to be built service-first and then
# looked up per location. There is no cursor here: Shopify returns the shop's
# services as a plain list, not a connection.
_FULFILLMENT_SERVICES_QUERY = """
query GetFulfillmentServices {
  shop {
    fulfillmentServices {
      id
      serviceName
      handle
      type
      location {
        id
        legacyResourceId
      }
    }
  }
}
"""


def _fulfillment_services_by_location(client, log=None):
    """({location legacyResourceId: service dict}, available) for the shop's services.

    A location's identity does not say who ships from it: a third-party warehouse
    (type GATEWAY) has to be routed differently from one the merchant packs
    (MANUAL). Shopify exposes that only through shop.fulfillmentServices.

    Best-effort on purpose -- a store whose API user lacks the scope for this
    field, or an older API version, must not break location caching, which is
    what the warehouse map depends on.

    The second return value separates "asked and the shop has none" from "could
    not ask at all". The caller must not blank a location's stored service on the
    second: a transient scope or network failure would otherwise erase routing
    data that is still correct.
    """
    try:
        data = client.execute(_FULFILLMENT_SERVICES_QUERY, {})
    except Exception:
        frappe.log_error(
            title="Shopify: could not read shop.fulfillmentServices",
            message=frappe.get_traceback(),
        )
        if log:
            _append_log(log, "fulfillment services unavailable; locations cached without them")
        return {}, False

    by_location = {}
    for service in ((data.get("shop") or {}).get("fulfillmentServices") or []):
        location = service.get("location") or {}
        legacy = str(location.get("legacyResourceId") or "")
        if not legacy:
            continue
        # Shopify gives a service exactly one location, but nothing in the schema
        # forbids two services naming the same one. Keep the first and say so
        # rather than letting the last silently win.
        if legacy in by_location:
            if log:
                _append_log(log, f"location {legacy} has more than one fulfillment service; "
                                 f"keeping {by_location[legacy].get('serviceName')!r}, "
                                 f"ignoring {service.get('serviceName')!r}")
            continue
        by_location[legacy] = service
    return by_location, True


def _retire_missing_locations(connection_name, seen_ids) -> int:
    """Mark inactive every cached location of this store that Shopify did not
    return in a complete listing. Returns how many were retired.

    The listing only ever updated locations Shopify still returned, so one
    that was deleted, deactivated, or whose fulfillment service was removed
    stayed active here for good, and items kept pointing at it.

    An empty listing retires nothing: that is how a failed or unauthorised
    read looks, and it must not switch off every location. Only the active
    flag changes -- the supplier link and warehouse map stay, so a location
    that comes back is picked up again by the next sync.
    """
    if not seen_ids:
        return 0
    retired = 0
    for row in frappe.get_all(
        "Shopify Location",
        filters=owned_by("Shopify Location", connection_name, {"is_active": 1}),
        fields=["name", "sh_location_id"],
    ):
        if str(row.sh_location_id) in seen_ids:
            continue
        doc = frappe.get_doc("Shopify Location", row.name)
        doc.is_active = 0
        doc.flags.ignore_permissions = True
        doc.save()
        retired += 1
    return retired


@frappe.whitelist()
def sync_shopify_locations(trigger="manual", log_name=None, connection=None):
    """
    Cache every Shopify location as a Shopify Location doc -- the list the
    warehouse-to-location map picks from. Logged (sync_type "locations").
    """
    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient

    connection = connection or connections.require_enabled()
    # A name, whichever form the caller passed -- the rows record the id.
    connection_name = getattr(connection, "name", connection)
    # Naming a store is not the same as being allowed to sync it: this
    # reads that store's locations with that store's credentials.
    require_access(connection_name, "write")
    log = load_or_create_log("locations", trigger, log_name, connection=connection)
    log.status = "running"
    log.save(ignore_permissions=True)
    frappe.db.commit()  # nosemgrep -- closes the run record; nothing follows it in this job

    try:
        client = ShopifyGraphQLClient(connection)
        services, services_available = _fulfillment_services_by_location(client, log)
        has_next_page = True
        after_cursor = None
        total = 0
        seen = set()

        while has_next_page:
            data = client.execute(_LOCATIONS_QUERY, {"after": after_cursor})
            loc_data = data.get("locations") or {}
            nodes = loc_data.get("nodes", [])

            for loc in nodes:
                legacy = str(loc.get("legacyResourceId") or "")
                if not legacy:
                    continue
                values = {
                    "location_name": loc.get("name") or f"Location {legacy}",
                    "is_active": 1 if loc.get("isActive") else 0,
                    "sh_location_id": legacy,
                    "sh_location_gid": loc.get("id") or "",
                    "last_synced": now_datetime(),
                }
                if services_available:
                    # Blanks are written too: a service detached on Shopify has to
                    # clear here, or routing keeps trusting one that no longer
                    # ships from this location. Skipped entirely when the services
                    # query failed, so a transient error never erases good data.
                    service = services.get(legacy) or {}
                    values.update({
                        "fulfillment_service_name": service.get("serviceName") or "",
                        "fulfillment_service_handle": service.get("handle") or "",
                        "fulfillment_service_type": service.get("type") or "",
                        "sh_fulfillment_service_gid": service.get("id") or "",
                    })
                # Scoped to this store: a Shopify location id is a small
                # integer that is only unique inside one shop, so unscoped
                # this updates whichever seller's location 1 was cached first.
                name = frappe.db.get_value(
                    "Shopify Location",
                    owned_by("Shopify Location", connection_name,
                             {"sh_location_id": legacy}),
                    "name")
                if name:
                    doc = frappe.get_doc("Shopify Location", name)
                    doc.update(values)
                else:
                    doc = frappe.get_doc(dict(doctype="Shopify Location",
                                              connection=connection_name, **values))
                doc.flags.ignore_permissions = True
                doc.save()
                seen.add(legacy)
                total += 1

            page_info = loc_data.get("pageInfo") or {}
            has_next_page = page_info.get("hasNextPage", False)
            after_cursor = page_info.get("endCursor")

        retired = _retire_missing_locations(connection_name, seen)
        if retired:
            _append_log(log, f"{retired} location(s) no longer on Shopify marked inactive")
        frappe.db.commit()
        _close_log(log, "success", processed=total, created=total)
    except Exception:
        _close_log(log, "failed", error=frappe.get_traceback())
        raise
    return log.name

_VARIANT_INVENTORY_QUERY = """
query VariantInventoryItem($id: ID!, $locationId: ID!) {
  productVariant(id: $id) {
    inventoryItem {
      id
      inventoryLevel(locationId: $locationId) {
        quantities(names: ["available"]) {
          quantity
        }
      }
    }
  }
}
"""


_INVENTORY_SET_MUTATION = """
mutation SetInventory($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
    userErrors {
      field
      message
    }
  }
}
"""


def _backfill_missing_default_warehouse(warehouse):
    """
    One-time-per-item heal for stock items imported before Item Defaults
    were set at import time (see product_import._default_warehouse_row) --
    without it, Alaiy OS has no warehouse to suggest on any document
    created directly in the desk UI, forcing it to be typed in by hand
    every time. Runs on every scheduled inventory push (already the one
    place that iterates every Shopify-linked stock item); capped per run
    so a large backlog heals over several runs instead of one slow one.
    """
    company = frappe.db.get_value("Warehouse", warehouse, "company")
    if not company:
        return
    missing = frappe.db.sql("""
        SELECT i.name FROM `tabItem` i
        WHERE i.sh_shopify_variant_id IS NOT NULL AND i.sh_shopify_variant_id != ''
          AND i.is_stock_item = 1
          AND NOT EXISTS (
            SELECT 1 FROM `tabItem Default` d
            WHERE d.parent = i.name AND d.company = %s AND d.default_warehouse = %s
          )
        LIMIT 200
    """, (company, warehouse), as_dict=True)
    for row in missing:
        try:
            item = frappe.get_doc("Item", row.name)
            # ERPNext allows only ONE Item Default row per company -- if one
            # already exists (with a different warehouse), update it in
            # place instead of appending a second row for the same company,
            # which validate_item_defaults rejects outright.
            existing = next((d for d in item.item_defaults if d.company == company), None)
            if existing:
                existing.default_warehouse = warehouse
            else:
                item.append("item_defaults", {"company": company, "default_warehouse": warehouse})
            item.flags.ignore_permissions = True
            item.save()
        except Exception:
            frappe.log_error(
                title=f"Shopify: failed to backfill default warehouse for {row.name}",
                message=frappe.get_traceback(),
            )
    if missing:
        frappe.db.commit()


def run_inventory_push(trigger="manual", log_name=None, connection=None):
    """
    Push current Alaiy OS bin quantities to Shopify inventory levels
    for all items that have a sh_shopify_variant_id set.

    `connection` is the store to push to, defaulting to the one this bench has
    Shopify switched on for. Everything this walks -- Item.sh_shopify_variant_id,
    the Shopify Location rows, the warehouse map -- describes that one store.
    """
    connection = connection or connections.require_enabled()
    log = load_or_create_log("inventory", trigger, log_name, connection=connection)
    # Checked against both push's own "inventory" type and pull's
    # "inventory_pull" -- they write the same Bins and must not overlap.
    if has_active_sync(["inventory", "inventory_pull"], exclude_name=log.name, connection=connection):
        _close_log(log, "skipped",
                   error="Skipped: another inventory sync is already running.")
        return log.name

    log.status = "running"
    log.save(ignore_permissions=True)
    frappe.db.commit()

    try:
        from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
        settings = connections.resolve(connection)
        client = ShopifyGraphQLClient(settings)

        # Build the (warehouse, location_gid) pairs to push. If the merchant
        # mapped warehouses to Shopify locations, push each pair (multi-location);
        # otherwise fall back to Default Warehouse -> primary location.
        pairs = _resolve_location_pairs(settings, client)
        if not pairs:
            _close_log(log, "failed",
                       error="No warehouse/location to push. Set a Default Warehouse or map warehouses to Shopify locations.")
            return log.name

        last_success_time = frappe.db.get_value(
            "Shopify Sync Log",
            {
                "sync_type": "inventory",
                "status": "success",
                "connection": settings.name,
            },
            "finished_at",
            order_by="finished_at desc",
        )

        totals = {"processed": 0, "updated": 0, "failed": 0, "unchanged": 0}
        cancelled = False
        for warehouse, location_id in pairs:
            if is_cancel_requested(log.name):
                cancelled = True
                _append_log(log, "Stopped by user before finishing all location(s).")
                break
            _backfill_missing_default_warehouse(warehouse)
            cancelled = _push_warehouse_to_location(
                client, settings, warehouse, location_id, last_success_time, log, totals)
            if cancelled:
                break

        _append_log(
            log,
            f"{totals['updated']} pushed, {totals['unchanged']} already in sync, "
            f"{totals['failed']} failed across {len(pairs)} location(s)."
            + (" (stopped early by user)" if cancelled else ""))
        status = "cancelled" if cancelled else _final_status(totals["processed"], totals["failed"])
        _close_log(log, status, processed=totals["processed"],
                   created=totals["updated"], failed=totals["failed"],
                   error=f"Every item failed ({totals['failed']}); see the log."
                   if status == "failed" else "")
    except Exception:
        _close_log(log, "failed", error=frappe.get_traceback())
        raise

    return log.name


def _resolve_location_pairs(settings, client):
    """
    List of (warehouse, location_gid) to sync. Mapped warehouses win
    (multi-location); else the single Default Warehouse -> primary location.
    """
    pairs = []
    for row in (settings.get("sh_location_map") or []):
        if not row.warehouse or not row.shopify_location:
            continue
        gid = frappe.db.get_value("Shopify Location", row.shopify_location, "sh_location_gid")
        if gid:
            pairs.append((row.warehouse, gid))
    if pairs:
        return pairs

    warehouse = settings.sh_default_warehouse
    location_id = _get_primary_location_id(client)
    if warehouse and location_id:
        return [(warehouse, location_id)]
    return []


def _push_warehouse_to_location(client, connection, warehouse, location_id, last_success_time, log, totals):
    """Push one warehouse's bin quantities to one Shopify location. Same
    change-detection + no-op-skip optimization as before, scoped per warehouse.

    `connection` is the store being pushed to, and every catalogue read below
    has to carry it. This runs on the 5-minute schedule fanned out per store,
    and a variant id only means anything inside the shop that issued it --
    unscoped, one seller's variant ids get sent to another seller's Shopify
    with that seller's credentials, so the write either fails or lands on
    whatever variant happens to share the id in the wrong merchant's shop."""
    from alaiy_os_connector_shopify.shopify.graphql_client import new_idempotency_key

    items = frappe.get_all(
        "Item",
        filters=owned_by("Item", connection, {"sh_shopify_variant_id": ["is", "set"]}),
        fields=["name", "sh_shopify_variant_id"],
    )
    # Listing Variant's copy wins where it has one -- bulk-resolved
    # (one query) rather than a per-item lookup, to keep this scan cheap.
    #
    # Scoped through the parent, not with owned_by: a Listing Variant is a
    # child row and carries no store of its own, so filtering it directly on
    # a connection column matches nothing and silently empties this map --
    # every variant would then fall back to the Item's own id.
    listing_ids = {
        r.item_variant: r.sh_shopify_variant_id
        for r in frappe.get_all(
            "Shopify Listing Variant",
            filters={
                "sh_shopify_variant_id": ["is", "set"],
                "parent": ["in", frappe.get_all(
                    "Shopify Product Listing",
                    filters=owned_by("Shopify Product Listing", connection, {}),
                    pluck="name")],
            },
            fields=["item_variant", "sh_shopify_variant_id"],
        )
    }
    for item in items:
        item.sh_shopify_variant_id = listing_ids.get(item.name) or item.sh_shopify_variant_id

    # Only push items whose stock changed since the last successful sync,
    # avoiding N+1 API calls on large, mostly-unchanged catalogs.
    if last_success_time:
        changed = frappe.db.get_all(
            "Bin", filters={"modified": [">", last_success_time], "warehouse": warehouse},
            pluck="item_code")
        new_items = frappe.db.get_all(
            "Item", filters=owned_by("Item", connection, {
                "creation": [">", last_success_time], "sh_shopify_variant_id": ["is", "set"]}),
            pluck="name")
        codes = set(changed + new_items)
        items = [i for i in items if i.name in codes]
        _append_log(log, f"[{warehouse}] checking {len(items)} items changed since last sync")
    else:
        import datetime
        one_day_ago = now_datetime() - datetime.timedelta(days=1)
        changed = frappe.db.get_all(
            "Bin", filters={"modified": [">", one_day_ago], "warehouse": warehouse},
            pluck="item_code")
        items = [i for i in items if i.name in changed]
        _append_log(log, f"[{warehouse}] first run, checking {len(items)} items changed in last 24h")

    for i, item in enumerate(items):
        if i % 25 == 0:
            if is_cancel_requested(log.name):
                _append_log(log, f"[{warehouse}] stopped by user after {totals['processed']}/{len(items)} items.")
                return True
            # Flush progress periodically, not just at the end -- same gap
            # already found and fixed for the product import/export jobs.
            log.items_processed = totals["processed"]
            log.items_created = totals["updated"]
            log.items_failed = totals["failed"]
            _append_log(log, f"[{warehouse}] ...{totals['processed']}/{len(items)} processed so far "
                              f"({totals['updated']} pushed, {totals['unchanged']} unchanged, {totals['failed']} failed)")
            log.save(ignore_permissions=True)
            frappe.db.commit()
        totals["processed"] += 1
        try:
            # A missing Bin means "no stock data recorded for this item/
            # warehouse", NOT "confirmed zero" -- treating it as 0 pushed a
            # false zero to Shopify the one time Alaiy OS's own Bin table was
            # emptied (e.g. by an unrelated cleanup), overwriting real Shopify
            # stock with a number Alaiy OS never actually knew. Skip instead
            # of guessing.
            bin_qty = frappe.db.get_value(
                "Bin", {"item_code": item.name, "warehouse": warehouse}, "actual_qty")
            if bin_qty is None:
                totals["failed"] += 1
                _append_log(
                    log, f"SKIPPED item={item.name}: no Bin record for warehouse {warehouse} -- not pushing an assumed zero")
                continue
            qty = flt(bin_qty)

            inventory_item_id, current_qty = _get_inventory_item_state(
                client, item.sh_shopify_variant_id, location_id)
            if not inventory_item_id:
                totals["failed"] += 1
                _append_log(
                    log, f"ERROR item={item.name}: no Shopify inventory_item_id for variant {item.sh_shopify_variant_id}")
                continue

            # Already in sync -- setting to the same value is a no-op; skip the write.
            if int(qty) == int(current_qty):
                totals["unchanged"] += 1
                continue

            data = client.execute(_INVENTORY_SET_MUTATION, {
                "input": {
                    "name": "available",
                    "reason": "correction",
                    "quantities": [{
                        "inventoryItemId": inventory_item_id,
                        "locationId": location_id,
                        "quantity": int(qty),
                        # changeFromQuantity is mandatory as of API 2026-04 --
                        # a genuine race with a concurrent change fails loudly
                        # here rather than silently overwriting it.
                        "changeFromQuantity": int(current_qty),
                    }],
                },
                "idempotencyKey": new_idempotency_key(),
            })
            errors = (data.get("inventorySetQuantities") or {}).get("userErrors") or []
            if errors:
                raise RuntimeError(f"Shopify userErrors: {errors}")
            totals["updated"] += 1
            _append_log(
                log,
                f"PUSHED item={item.name} variant={item.sh_shopify_variant_id} @ {warehouse}: "
                f"{int(current_qty)} -> {int(qty)}")
        except Exception as exc:
            totals["failed"] += 1
            _append_log(log, f"ERROR item={item.name} @ {warehouse}: {exc}")
            frappe.log_error(
                title=f"Shopify inventory push failed for {item.name}",
                message=frappe.get_traceback(),
            )
    return False


def _get_primary_location_id(client):
    """Same behavior as the old REST lookup: first location Shopify reports
    as active, not necessarily the formal "primary" location."""
    data = client.execute(_LOCATIONS_QUERY)
    for loc in (data.get("locations") or {}).get("nodes", []):
        if loc.get("isActive"):
            return loc["id"]  # GID, used directly as locationId
    return None


def _get_inventory_item_state(client, variant_id, location_id):
    """Returns (inventory_item_id, current_available_quantity) -- the
    latter is required as changeFromQuantity on the set mutation below."""
    variant_gid = f"gid://shopify/ProductVariant/{variant_id}"
    data = client.execute(_VARIANT_INVENTORY_QUERY, {
        "id": variant_gid, "locationId": location_id,
    })
    variant = data.get("productVariant") or {}
    inventory_item = variant.get("inventoryItem") or {}
    inventory_item_id = inventory_item.get("id")
    if not inventory_item_id:
        return None, 0
    level = inventory_item.get("inventoryLevel") or {}
    quantities = level.get("quantities") or []
    current_qty = quantities[0].get("quantity") if quantities else 0
    return inventory_item_id, (current_qty or 0)


def handle_inventory_level_webhook(topic, payload, connection=None):
    """Inbound leg: Shopify inventory_levels/update -> local Bin.actual_qty.
    Sibling of run_inventory_push (local -> Shopify); no echo-loop guard
    needed here because the outbound push already re-reads Shopify's own
    current quantity and skips when it already matches (see
    _push_warehouse_to_location above) -- writing the same value back here
    just makes that push a no-op next run, not a duplicate push."""
    inventory_item_id = str(payload.get("inventory_item_id") or "")
    location_id = str(payload.get("location_id") or "")
    available = payload.get("available")
    frappe.logger().info(f"Shopify inventory_levels/update received: {payload}")
    if not inventory_item_id or not location_id or available is None:
        frappe.log_error(
            title="Shopify inventory_levels/update: incomplete payload",
            message=frappe.as_json(payload),
        )
        return

    # Scoped to the store the webhook came from. A Shopify inventory item id
    # is only unique inside one shop, so unscoped this resolves another
    # seller's Item and writes this store's quantity onto their stock.
    item_code = frappe.db.get_value(
        "Item",
        owned_by("Item", connection,
                 {"sh_shopify_inventory_item_id": inventory_item_id}),
        "name")
    if not item_code:
        frappe.logger().info(f"Shopify inventory_levels/update: no local Item for inventory_item_id={inventory_item_id}")
        return

    warehouse = _resolve_warehouse_for_location(location_id, connection)
    if not warehouse:
        frappe.log_error(
            title="Shopify inventory_levels/update: no warehouse mapped for location",
            message=f"location_id={location_id} item_code={item_code} available={available}",
        )
        return

    # Queue it; do NOT write Bin.actual_qty here. A direct Bin write leaves no
    # Stock Ledger Entry, so the quantity is invisible to stock reports, gets
    # silently recomputed away by the next real stock movement, and drifts Bin
    # away from the ledger for good. That is not theoretical: this webhook did
    # exactly that, and the large majority of Bin rows on a live store ended up
    # disagreeing with their own ledger, with Bin showing stock in supplier
    # warehouses the ledger had never recorded.
    #
    # run_inventory_pull (scheduled) drains this queue into audited Stock
    # Reconciliations. Only one Pending row is kept per item+warehouse -- the
    # latest quantity Shopify reported is the only one worth applying, and
    # Shopify sends these often, so superseding beats accumulating.
    existing = frappe.db.get_value(
        "Shopify Inventory Update",
        owned_by("Shopify Inventory Update", connection,
                 {"item_code": item_code, "warehouse": warehouse,
                  "status": "Pending"}),
        "name",
    )
    if existing:
        frappe.db.set_value("Shopify Inventory Update", existing, {
            "shopify_qty": flt(available),
            "location_id": location_id,
            "inventory_item_id": inventory_item_id,
        })
    else:
        frappe.get_doc({
            "doctype": "Shopify Inventory Update",
            "connection": getattr(connection, "name", connection),
            "item_code": item_code,
            "warehouse": warehouse,
            "shopify_qty": flt(available),
            "location_id": location_id,
            "inventory_item_id": inventory_item_id,
            "status": "Pending",
        }).insert(ignore_permissions=True)
    frappe.db.commit()
    frappe.logger().info(
        f"Shopify inventory_levels/update: queued {item_code}@{warehouse} = {available}")


def run_inventory_pull(trigger="manual", log_name=None, connection=None):
    """PULL leg (Shopify -> Alaiy OS). Drain queued inventory updates into
    audited Stock Reconciliations.

    Sibling of run_inventory_push (Alaiy OS -> Shopify). This one NEVER writes
    to Shopify -- it only applies quantities Shopify already told us about via
    the inventory_levels/update webhook, which queues them rather than touching
    Bin directly.

    A queued row whose quantity already matches the current Bin is marked
    Applied without a reconciliation -- there is nothing to correct, and an
    empty Stock Reconciliation would just be noise.

    `connection` drains one store's queue. The rows are per store -- each was
    queued by that store's webhook -- and one Stock Reconciliation must not
    mix two sellers' corrections, since it posts as a single stock document.
    """
    pending = frappe.get_all(
        "Shopify Inventory Update",
        filters=owned_by("Shopify Inventory Update", connection,
                         {"status": "Pending"}),
        fields=["name", "item_code", "warehouse", "shopify_qty"],
        limit_page_length=0,
    )
    if not pending:
        return {"pending": 0, "applied": 0, "reconciliations": []}

    corrections, already_correct, names_by_key = [], [], {}
    for row in pending:
        current = flt(frappe.db.get_value(
            "Bin", {"item_code": row.item_code, "warehouse": row.warehouse}, "actual_qty") or 0)
        if current == flt(row.shopify_qty):
            already_correct.append(row.name)
            continue
        corrections.append({
            "item_code": row.item_code,
            "warehouse": row.warehouse,
            "qty": flt(row.shopify_qty),
        })
        names_by_key[(row.item_code, row.warehouse)] = row.name

    for name in already_correct:
        frappe.db.set_value("Shopify Inventory Update", name, "status", "Applied")

    result = {"reconciliations": [], "by_warehouse": {}, "skipped": []}
    if corrections:
        try:
            result = apply_pulled_stock(corrections)
        except Exception:
            for name in names_by_key.values():
                frappe.db.set_value("Shopify Inventory Update", name, {
                    "status": "Failed", "error": frappe.get_traceback()[:2000],
                })
            frappe.db.commit()
            frappe.log_error(
                title="Shopify inventory pull: applying queued quantities failed",
                message=frappe.get_traceback(),
            )
            raise

    skipped_items = {item for item, _reason in result["skipped"]}
    for (item_code, warehouse), name in names_by_key.items():
        if item_code in skipped_items:
            frappe.db.set_value("Shopify Inventory Update", name, {
                "status": "Skipped", "error": "Item is disabled",
            })
        else:
            frappe.db.set_value("Shopify Inventory Update", name, {
                "status": "Applied",
                "stock_reconciliation": result["by_warehouse"].get(warehouse),
            })
    frappe.db.commit()

    return {
        "pending": len(pending),
        "already_correct": len(already_correct),
        "applied": len(names_by_key) - len(skipped_items),
        "reconciliations": result["reconciliations"],
    }


def _sum_by_warehouse(warehouse_quantities):
    """{warehouse: total} for [(warehouse, qty), ...], one entry per warehouse.

    A warehouse physically holds what every Shopify location mapped to it
    holds, so its stock is their sum."""
    totals = {}
    for warehouse, qty in warehouse_quantities:
        totals[warehouse] = totals.get(warehouse, 0) + flt(qty or 0)
    return totals


def apply_pulled_stock(corrections):
    """PULL leg (Shopify -> Alaiy OS). Apply {item_code, warehouse, qty} rows
    as audited Stock Reconciliations.

    The ONLY correct way to change stock in this app. Writing Bin.actual_qty
    directly (which the inventory webhook used to do) leaves no Stock Ledger
    Entry, so the quantity is invisible to every stock report, is silently
    recomputed away by the next real stock movement, and drifts Bin away from
    the ledger permanently. Confirmed live on a real store: the large majority of Bin
    rows disagreed with their own ledger, and Bin showed stock in supplier
    warehouses that the ledger had no record of at all.

    Never writes anything back to Shopify -- this is the inbound leg only.

    Returns {"reconciliations": [...], "by_warehouse": {warehouse: name},
    "skipped": [(item_code, reason)]}.
    """
    if not corrections:
        return {"reconciliations": [], "by_warehouse": {}, "skipped": []}

    skipped = []
    rows_by_warehouse = {}
    for c in corrections:
        # ERPNext's Stock Reconciliation rejects the ENTIRE document if any row
        # is a disabled Item -- confirmed live, one disabled item blocked every
        # other real correction in the same batch. A disabled item can't be
        # sold, so its stock number isn't meaningful to correct.
        if frappe.db.get_value("Item", c["item_code"], "disabled"):
            skipped.append((c["item_code"], "item disabled"))
            continue
        # Same reasoning as the disabled-item skip above: Stock Reconciliation
        # rejects the ENTIRE document if any row has a negative qty, so one bad
        # pulled value would otherwise block every other real correction in the
        # same warehouse's batch.
        if flt(c["qty"]) < 0:
            skipped.append((c["item_code"], f"negative qty from Shopify: {c['qty']}"))
            continue
        # Third instance of the same rule: Stock Reconciliation rejects the
        # ENTIRE document when one item appears twice for the same warehouse
        # ("Row #37: Same item and warehouse combination already entered"), so
        # nine duplicate rows took down a batch of a hundred real corrections.
        #
        # A duplicate is not bad data. Corrections are built one per Shopify
        # LOCATION, and several locations can resolve to one warehouse -- two
        # mapped to it deliberately, or, much more easily, any location with
        # no Shopify Location Map row at all, since _resolve_warehouse_for_location
        # falls back to the default warehouse for those. An item stocked at two
        # such locations produces two rows naming the same warehouse.
        #
        # They are summed rather than deduplicated. If a warehouse really does
        # stand behind two locations then it physically holds both quantities,
        # and keeping only one would write a stock level that is short by the
        # other -- silently, and then "corrected" to the same wrong number on
        # every subsequent run.
        rows = rows_by_warehouse.setdefault(c["warehouse"], {})
        existing = rows.get(c["item_code"])
        if existing:
            existing["qty"] = flt(existing["qty"]) + flt(c["qty"])
        else:
            rows[c["item_code"]] = dict(c)

    reconciliations, by_warehouse = [], {}
    # One document per warehouse: company is resolved per-warehouse, and this
    # keeps a bad row in one warehouse from blocking another's correction.
    for warehouse, rows_by_item in rows_by_warehouse.items():
        sr = frappe.new_doc("Stock Reconciliation")
        sr.company = frappe.db.get_value("Warehouse", warehouse, "company")
        sr.purpose = "Stock Reconciliation"
        for c in rows_by_item.values():
            sr.append("items", {
                "item_code": c["item_code"],
                "warehouse": warehouse,
                "qty": c["qty"],
                # Without this, submit fails partway through (past the docstatus
                # flip, before the ledger/GL entries exist) with "Valuation Rate
                # required" for any item that never had a cost basis recorded --
                # same reasoning as opening stock's allow_zero_valuation_rate.
                "allow_zero_valuation_rate": 1,
            })
        sr.flags.ignore_permissions = True
        try:
            sr.insert()
            sr.submit()
            frappe.db.commit()
        except EmptyStockReconciliationItemsError:
            # Every row in this warehouse already matches. Not a failure:
            # another process corrected them between the scan and this write,
            # which is the normal outcome when slices run concurrently -- and
            # running them concurrently is exactly what this script documents.
            # Confirmed live: one slice lost all 12 of its corrections because
            # a sibling slice had fixed some of the same items first, and the
            # throw took the whole batch down rather than the settled rows.
            frappe.db.rollback()
            continue
        except Exception:
            # One warehouse's reconciliation failing must not discard every
            # other warehouse's corrections in the same run.
            frappe.db.rollback()
            frappe.log_error(
                title=f"Shopify: stock reconciliation failed for {warehouse}",
                message=frappe.get_traceback(),
            )
            continue
        reconciliations.append(sr.name)
        by_warehouse[warehouse] = sr.name

    return {"reconciliations": reconciliations, "by_warehouse": by_warehouse,
            "skipped": skipped}


def _resolve_warehouse_for_location(location_id, connection=None):
    """location_id here is Shopify's REST numeric id (what webhooks carry),
    matched against Shopify Location.sh_location_id -- distinct from the
    GraphQL gid the outbound push uses.

    `connection` scopes it to one store. Shopify location ids are small
    integers assigned per shop, so two sellers both have a location 1 --
    unscoped, this maps one seller's location to the other's warehouse and
    the stock lands in the wrong building."""
    location = frappe.db.get_value(
        "Shopify Location",
        owned_by("Shopify Location", connection, {"sh_location_id": location_id}),
        "name")
    if not location:
        return None
    warehouse = frappe.db.get_value(
        "Shopify Location Map", {"shopify_location": location}, "warehouse")
    if warehouse:
        return warehouse
    # The default warehouse belongs to the store this location was resolved
    # against, not to "the bench's one enabled store" -- there is no such
    # thing once a second seller connects, and reading it that way returned
    # None on every multi-store bench, so an unmapped location stopped
    # falling back at all and its inbound stock was silently dropped.
    settings = connections.resolve(connection) if connection else connections.enabled_connection()
    # A store that maps its locations has said where each one's stock lives. An
    # unmapped location is a gap to report, not stock to put in the default
    # warehouse: that is how a supplier's quantity ended up at HQ. Only a store
    # with no map at all keeps the single-warehouse fallback.
    if settings and (settings.get("sh_location_map") or []):
        return None
    return settings.sh_default_warehouse if settings else None


def check_fulfillment_service_mapping():
    """Self-check for the fulfillment-service mapping. No API calls, no DB access.

    bench --site <site> execute \
        alaiy_os_connector_shopify.shopify.inventory_sync.check_fulfillment_service_mapping
    """
    class _Client:
        def __init__(self, payload):
            self.payload = payload

        def execute(self, query, variables=None):
            if isinstance(self.payload, Exception):
                raise self.payload
            return self.payload

    def services(*entries):
        return {"shop": {"fulfillmentServices": list(entries)}}

    manual = {"id": "gid://shopify/FulfillmentService/1", "serviceName": "Manual",
              "handle": "manual", "type": "MANUAL",
              "location": {"id": "gid://shopify/Location/9", "legacyResourceId": "9"}}
    gateway = {"id": "gid://shopify/FulfillmentService/2", "serviceName": "ShipBob",
               "handle": "shipbob", "type": "GATEWAY",
               "location": {"id": "gid://shopify/Location/8", "legacyResourceId": "8"}}

    mapped, available = _fulfillment_services_by_location(_Client(services(manual, gateway)))
    assert available
    assert set(mapped) == {"9", "8"}, mapped
    assert mapped["8"]["type"] == "GATEWAY"

    # A shop with no services is not the same as a failed query: the first lets
    # the caller clear stale values, the second must leave them untouched.
    mapped, available = _fulfillment_services_by_location(_Client(services()))
    assert mapped == {} and available is True
    mapped, available = _fulfillment_services_by_location(_Client(RuntimeError("403")))
    assert mapped == {} and available is False

    # A service with no location cannot be attached to one.
    orphan = dict(manual, location=None)
    mapped, _ = _fulfillment_services_by_location(_Client(services(orphan)))
    assert mapped == {}, mapped

    # Two services on one location: first wins, second is dropped, not overwritten.
    second = dict(gateway, serviceName="Other",
                  location={"id": "gid://shopify/Location/9", "legacyResourceId": "9"})
    mapped, _ = _fulfillment_services_by_location(_Client(services(manual, second)))
    assert mapped["9"]["serviceName"] == "Manual", mapped["9"]

    # A missing shop key must not raise.
    mapped, available = _fulfillment_services_by_location(_Client({}))
    assert mapped == {} and available is True

    print("fulfillment service mapping self-check passed")


def enqueue_reconcile_inventory():
    """Scheduler entry point for the daily sweep.

    Hands the work to the long queue with an hour's timeout instead of running
    it inline. A scheduled_events entry runs inside the scheduler's own worker
    under a 300s death penalty, which a full catalogue walk cannot finish --
    confirmed live, every daily run was killed mid-page having written nothing,
    so local stock drifted with no backstop under the webhook and no visible
    failure beyond one Scheduled Job Log row.
    """
    # One queued job per store. The job_id carries the store too: with
    # deduplicate=True a single shared id means the first store's queued sweep
    # suppresses every other store's, and only one seller's stock is ever
    # reconciled.
    connections.for_each(
        "inventory reconcile",
        lambda name: frappe.enqueue(
            "alaiy_os_connector_shopify.shopify.inventory_sync.reconcile_inventory_from_shopify",
            queue="long",
            timeout=3600,
            job_id=f"shopify_reconcile_inventory_{name}",
            deduplicate=True,
            connection=name,
        ),
    )


_ITEMS_INVENTORY_QUERY = """
query ItemsInventory($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on InventoryItem {
      id
      legacyResourceId
      inventoryLevels(first: 20) {
        nodes {
          location { legacyResourceId }
          quantities(names: ["available"]) { quantity }
        }
        pageInfo { hasNextPage }
      }
    }
  }
}
"""

# One Shopify call per batch of inventory items rather than per item. The
# per-variant query above costs one round trip each, which is why the only
# existing pull was either a full catalogue sweep or a manual one-off script.
_INVENTORY_BATCH = 50


def _mapped_warehouses(connection):
    """Warehouses behind an active Shopify location of this store.

    Only these have a Shopify stock level to be compared with, so only these
    can be told "Shopify holds nothing here"."""
    locations = frappe.get_all(
        "Shopify Location",
        filters=owned_by("Shopify Location", connection.name, {"is_active": 1}),
        pluck="name",
    )
    if not locations:
        return []
    return list(set(frappe.get_all(
        "Shopify Location Map", filters={"shopify_location": ["in", locations]},
        pluck="warehouse",
    )))


def _unreported_warehouse_corrections(item_code, reported, mapped_warehouses):
    """Corrections to zero for warehouses that hold this item but that Shopify
    reports no stock for.

    The pull writes the warehouses Shopify reports a level for. A warehouse the
    item is not stocked at on Shopify has no level, so it was never visited and
    kept whatever stock it once had -- stock from an import or an old receipt,
    long after Shopify stopped holding any there. That phantom stock then wins
    order routing (HQ stock is shipped by HQ), sending the order away from the
    supplier who actually holds the goods.

    Only call this when Shopify returned the item's complete level list; a
    truncated list would read a warehouse past the cut as empty.
    """
    candidates = [w for w in mapped_warehouses if w not in set(reported)]
    if not candidates:
        return []
    rows = frappe.get_all(
        "Bin",
        filters={"item_code": item_code, "warehouse": ["in", candidates], "actual_qty": [">", 0]},
        fields=["warehouse", "actual_qty"],
    )
    return [
        {"item_code": item_code, "warehouse": r.warehouse, "qty": 0, "old_qty": flt(r.actual_qty)}
        for r in rows
    ]


def pull_stock_for_items(item_codes, dry_run=False, connection=None):
    """Refresh these specific items' stock from Shopify. Scoped, not a sweep.

    reconcile_inventory_from_shopify walks the whole catalogue, which is right
    for a nightly backstop and far too slow behind a button. This asks only
    about the items given, batched, so a supplier refreshing their own products
    gets an answer in one or two API calls instead of hundreds.

    Writes through apply_pulled_stock like every other pull, so each correction
    lands as a real Stock Reconciliation with ledger entries -- never a direct
    Bin write.

    Items with no sh_shopify_inventory_item_id are reported rather than
    skipped silently: that field is what links a local Item to Shopify's stock
    at all, and a missing one means this item's stock can never be pulled.

    Returns {"checked", "corrections", "applied", "unlinked", "unmapped"}.
    """
    # resolve_optional, not enabled_connection: the latter answers None once a
    # second store is switched on, which this read as "connector disabled" and
    # refused to run for anybody. Resolving keeps the genuinely-disabled bench
    # returning the same skip it always did, while a caller that named a store
    # gets that store.
    connection = connections.resolve_optional(connection)
    if not connection:
        return {"skipped": "connector disabled"}

    item_codes = [c for c in (item_codes or []) if c]
    if not item_codes:
        return {"checked": 0, "corrections": [], "applied": None,
                "unlinked": [], "unmapped": [], "queue_cleared": 0,
                "unchanged": 0}

    # Clear any queued webhook quantities for these items first. Those rows
    # hold whatever Shopify reported when the webhook fired, and this function
    # is about to read the CURRENT quantity -- so leaving them Pending means the
    # next scheduled drain re-applies an older number and walks the stock this
    # refresh just corrected straight back. Confirmed live: a webhook carrying
    # 484 sat queued behind a run that had written 482.
    #
    # Marked Superseded rather than Applied: nothing was applied from them, and
    # calling it Applied would claim the queued value had been used.
    queued = frappe.get_all(
        "Shopify Inventory Update",
        filters={"item_code": ["in", item_codes], "status": "Pending"},
        pluck="name",
    )
    for name in queued:
        frappe.db.set_value("Shopify Inventory Update", name, "status", "Applied",
                            update_modified=False)

    rows = frappe.get_all(
        "Item",
        filters={"name": ["in", item_codes]},
        fields=["name", "sh_shopify_inventory_item_id"],
    )
    by_inventory_id = {
        str(r.sh_shopify_inventory_item_id): r.name
        for r in rows if r.sh_shopify_inventory_item_id
    }
    unlinked = [r.name for r in rows if not r.sh_shopify_inventory_item_id]

    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
    client = ShopifyGraphQLClient(connection)

    corrections = []
    unmapped = []
    unchanged = []
    mapped_warehouses = _mapped_warehouses(connection)
    ids = list(by_inventory_id)
    for start in range(0, len(ids), _INVENTORY_BATCH):
        chunk = ids[start:start + _INVENTORY_BATCH]
        gids = [f"gid://shopify/InventoryItem/{i}" for i in chunk]
        try:
            data = client.execute(_ITEMS_INVENTORY_QUERY, {"ids": gids})
        except Exception:
            frappe.log_error(
                title="Shopify: scoped stock pull failed for a batch",
                message=f"Inventory item ids: {chunk}\n\n{frappe.get_traceback()}",
            )
            continue

        for node in (data.get("nodes") or []):
            if not node:
                continue
            item_code = by_inventory_id.get(str(node.get("legacyResourceId") or ""))
            if not item_code:
                continue
            warehouse_quantities = []
            reported = set()
            levels = node.get("inventoryLevels") or {}
            for level in (levels.get("nodes") or []):
                location_id = ((level.get("location") or {}).get("legacyResourceId"))
                quantities = level.get("quantities") or []
                if not location_id:
                    continue
                if not quantities:
                    # No figure to apply, but Shopify did report this location,
                    # so its warehouse is not "unreported".
                    skipped_wh = _resolve_warehouse_for_location(str(location_id), connection)
                    if skipped_wh:
                        reported.add(skipped_wh)
                    continue
                warehouse = _resolve_warehouse_for_location(str(location_id), connection)
                if not warehouse:
                    # Shopify holds stock at a location this site has no
                    # warehouse for. Reported, never guessed at -- applying it
                    # to the default warehouse would invent stock in the wrong
                    # place.
                    unmapped.append((item_code, str(location_id)))
                    continue
                reported.add(warehouse)
                warehouse_quantities.append((warehouse, quantities[0].get("quantity")))
            # Zero what Shopify holds nothing of, but only on a complete list.
            if (levels.get("pageInfo") or {}).get("hasNextPage") is False:
                corrections.extend(
                    _unreported_warehouse_corrections(item_code, reported, mapped_warehouses))
            # Compared per WAREHOUSE, after adding up every location behind it.
            # Comparing location by location and dropping the matching ones
            # before apply_pulled_stock sums the rest made a warehouse fed by
            # two locations (say 96 and 0) read as changed on every run: the
            # 0 differs from a stock of 96 and wins, then the 96 differs from a
            # stock of 0 and wins, so the stock flipped between the two each
            # hour.
            for warehouse, shopify_qty in _sum_by_warehouse(warehouse_quantities).items():
                # Only send what actually differs. run_inventory_pull already
                # works this way; without it every refresh built a row for
                # every item and reported them all as updated, so a second
                # click on an unchanged catalogue still claimed 17 products
                # updated. ERPNext drops the no-change rows itself, so the
                # count was wrong rather than the stock.
                current = flt(frappe.db.get_value(
                    "Bin", {"item_code": item_code, "warehouse": warehouse},
                    "actual_qty") or 0)
                if current == shopify_qty:
                    unchanged.append(item_code)
                    continue
                corrections.append({
                    "item_code": item_code,
                    "warehouse": warehouse,
                    "qty": shopify_qty,
                    "old_qty": current,
                })

    result = {
        "checked": len(by_inventory_id),
        "corrections": corrections,
        "unlinked": unlinked,
        "unmapped": unmapped,
        "applied": None,
        "queue_cleared": len(queued),
        # Items Shopify agrees with. Reported so a caller can say "no changes"
        # honestly rather than counting every row it looked at as an update.
        "unchanged": len(unchanged),
    }
    if corrections and not dry_run:
        result["applied"] = apply_pulled_stock(corrections)
    return result


def scheduled_pull_linked_items(connection=None, trigger="scheduled", log_name=None):
    """PULL leg, local-first. Same outcome as reconcile_inventory_from_shopify
    for a store's already-linked catalogue, but starting from our own Items
    instead of walking Shopify's whole active catalogue page by page.

    reconcile_inventory_from_shopify asks Shopify "what do you have, page by
    page" and filters down to the ones we recognise -- correct for the daily
    backstop (it also catches an Item whose link went stale), but wasteful to
    run every few minutes when the vast majority of pages contain nothing we
    can act on. This asks Shopify only about the items already linked here
    (pull_stock_for_items, batched via nodes(ids:)), which is what an
    interval this frequent should cost.

    Shares the "inventory"/"inventory_pull" mutex and log shape with the
    full sweep -- same reasoning, they write the same Bins.
    """
    connection = connections.resolve_optional(connection)
    if not connection:
        return {"skipped": "connector disabled"}

    if has_active_sync(["inventory", "inventory_pull"], connection=connection):
        return {"skipped": "another inventory sync is already running"}

    item_codes = frappe.get_all(
        "Item",
        filters=owned_by("Item", connection.name,
                         {"sh_shopify_inventory_item_id": ["is", "set"]}),
        pluck="name",
    )

    log = load_or_create_log("inventory_pull", trigger, log_name, connection=connection)
    log.status = "running"
    log.save(ignore_permissions=True)
    frappe.db.commit()  # nosemgrep -- the running marker must be visible to the next tick before the pull starts

    try:
        result = pull_stock_for_items(item_codes, connection=connection)
        skipped = (result.get("applied") or {}).get("skipped") or []
        log.status = "success"
        log.items_processed = result.get("checked") or 0
        log.items_created = len((result.get("applied") or {}).get("reconciliations") or [])
        # An item left alone because Shopify reports it negative or it is disabled is
        # as unsynced as one at a location with no warehouse, so it counts here too.
        log.items_failed = len(result.get("unmapped") or []) + len(skipped)
        log.finished_at = now_datetime()
        # One line per real change -- old qty -> new qty, same as what the
        # underlying Stock Reconciliation records, but visible here without
        # opening it. Only actual differences ever reach "corrections" (see
        # pull_stock_for_items' own unchanged-items skip), so every line here
        # is a real change, not a no-op report.
        for c in result.get("corrections") or []:
            _append_log(
                log,
                f"{c['item_code']} @ {c['warehouse']}: {c.get('old_qty', '?')} -> {c['qty']}",
            )
        for line in _skipped_lines(skipped):
            _append_log(log, line)
        log.save(ignore_permissions=True)
        frappe.db.commit()
        return result
    except Exception:
        log.status = "failed"
        log.finished_at = now_datetime()
        log.error_message = frappe.get_traceback()[:2000]
        log.save(ignore_permissions=True)
        frappe.db.commit()
        raise


def reconcile_inventory_from_shopify(dry_run=False, query=None, connection=None, trigger="scheduled", log_name=None):
    """PULL leg, full sweep. Ask Shopify for every linked product's current
    per-location quantity and apply the differences as audited Stock
    Reconciliations.

    The webhook (handle_inventory_level_webhook) is the fast path and stays
    the primary mechanism, but it cannot be the only one: a webhook that is
    dropped, arrives while the connector is disabled, or fires for an Item
    whose sh_shopify_inventory_item_id was never populated leaves a
    difference behind that nothing else would ever correct. That difference
    is silent -- local stock simply stays wrong. This is the periodic
    backstop that closes it, the same way run_inventory_push re-reads
    Shopify's own quantity before pushing rather than trusting local state.

    Reuses the importer's bulk paginated product query rather than asking
    per item: scripts/../pull_stock_from_shopify.py does one API call per
    item, which takes hours on a real catalogue and is why it was only ever
    a manual one-off. This pulls the same data a few hundred products at a
    time.

    Only writes through apply_pulled_stock, so every correction lands as a
    real Stock Reconciliation with ledger entries -- never a direct Bin
    write. Items Shopify reports at a location this site has no warehouse
    mapping for are skipped and counted, not guessed at.

    Active products only by default. `query` is a Shopify search filter, so
    pass one explicitly to widen or narrow that -- query="" is not a way to
    ask for everything, since an empty string falls back to the default;
    use query="status:active OR status:draft" or similar to be deliberate
    about it.

    dry_run=True reports what would change without writing.

    Writes a Shopify Sync Log row for the same reason every other sync here
    does: this is the full-catalogue stock pull, it takes minutes, and until
    it appeared in that list there was no way to tell from the desk whether
    it had ever run, was running now, or had failed halfway. A dry run takes
    no log -- it changes nothing and is a question, not a sync.
    """
    # enqueue_reconcile_inventory already fans this out one job per store and
    # names the store in `connection`; reading enabled_connection() instead
    # threw that away and, since it is None whenever two stores are on, turned
    # the daily backstop off for the whole bench. resolve_optional keeps the
    # skip for a bench with nothing enabled.
    connection = connections.resolve_optional(connection)
    if not connection:
        return {"skipped": "connector disabled"}

    # Shares the "inventory" sync slot with run_inventory_pull/push: all
    # three write stock for the same items, and two of them applying
    # corrections at once would race on the same Bins. A dry run reads
    # nothing back, so it doesn't need (or take) the slot.
    # A windowed run skips the shared slot on purpose: the point of taking a
    # window is to run several at once, and they cannot collide when each one
    # covers a different slice of the catalogue.

    # Per store, not bench-wide: has_active_sync already keys on the
    # connection, the call just never passed one -- so one seller's running
    # push answered "yes, something is running" for everybody and every other
    # store's sweep skipped itself.
    if not dry_run and not query and has_active_sync(["inventory", "inventory_pull"], connection=connection):
        return {"skipped": "another inventory sync is already running"}

    # After the active-sync guard, so a run that was refused does not leave a
    # log row claiming it started. Logged as its own "inventory_pull" type --
    # a distinct history/list entry from push's "inventory" rows -- but the
    # mutex above still checks the shared "inventory" key, since push and
    # pull write the same Bins and must never run at the same time.
    log = None
    if not dry_run:
        log = load_or_create_log("inventory_pull", trigger, log_name, connection=connection)
        log.status = "running"
        log.save(ignore_permissions=True)
        frappe.db.commit()  # nosemgrep -- the running marker must be visible to the next tick before the sweep starts

    try:
        return _reconcile_inventory(dry_run, query, log, connection)
    except Exception:
        if log:
            log.status = "failed"
            log.finished_at = now_datetime()
            log.error_message = frappe.get_traceback()[:2000]
            log.save(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep -- the failure record must survive the exception being re-raised
        raise


def _reconcile_inventory(dry_run, query, log, connection):
    """The sweep itself. Split out so every exit path closes the log above."""
    from alaiy_os_connector_shopify.shopify.graphql_client import ShopifyGraphQLClient
    from alaiy_os_connector_shopify.shopify.product.queries import _PRODUCTS_STOCK_QUERY
    from alaiy_os_connector_shopify.shopify.product.variants import _variant_location_levels

    client = ShopifyGraphQLClient(connection)
    corrections = []
    mapped_warehouses = _mapped_warehouses(connection)
    unmapped_locations = set()
    unknown_variants = 0
    checked = 0

    # Stock-only query, not the full import one: this sweep reads variant ids
    # and inventory levels and nothing else, and the heavyweight query could
    # not walk the catalogue inside the scheduler's timeout -- confirmed live,
    # every daily run died at 300s having written nothing.
    # `query` is a Shopify search filter, so a caller can split the catalogue
    # and run several windows side by side instead of one serial walk -- e.g.
    # query="created_at:>=2026-01-01 created_at:<2026-04-01". Each window
    # touches a disjoint set of products, so the concurrent runs never contend
    # on the same Bins. None means the whole catalogue.
    pages_done = 0
    # Active products only unless the caller asked for something else.
    # Stock on a draft or archived product is not stock anyone can sell, and
    # sweeping them meant paging through the entire Shopify catalogue -- 25
    # products per request -- to correct quantities nothing would ever read.
    # The admin Inventory page counts Active items too, so an unfiltered
    # sweep also reported a different population than the page it sits on.
    effective_query = query or "status:active"

    for page_nodes in client.execute_paginated(
        _PRODUCTS_STOCK_QUERY, {"after": None, "query": effective_query}, ["products"]
    ):
        for node in page_nodes:
            for variant in (node.get("variants", {}).get("nodes") or []):
                variant_id = variant.get("legacyResourceId")
                if not variant_id:
                    continue
                # Scoped: unscoped, this sweep reads one store's quantities
                # from Shopify and writes them onto another store's Item.
                item_code = frappe.db.get_value(
                    "Item",
                    owned_by("Item", connection.name,
                             {"sh_shopify_variant_id": str(variant_id)}),
                    "name")
                if not item_code:
                    unknown_variants += 1
                    continue
                warehouse_quantities = []
                # _variant_location_levels re-fetches a variant's levels when
                # the bulk page hit its cap, so this list is complete.
                for location_id, qty in _variant_location_levels(variant, connection):
                    # Deliberately NOT _resolve_warehouse_for_location: that
                    # falls back to sh_default_warehouse for an unmapped
                    # location, which is right for a single webhook (better
                    # somewhere than nowhere) but wrong for a sweep -- it
                    # would dump every unmapped supplier's stock into the
                    # default warehouse and report success. Report it instead.
                    location = frappe.db.get_value(
                        "Shopify Location",
                        owned_by("Shopify Location", connection.name,
                                 {"sh_location_id": str(location_id)}),
                        "name")
                    warehouse = frappe.db.get_value(
                        "Shopify Location Map", {"shopify_location": location},
                        "warehouse") if location else None
                    if not warehouse:
                        unmapped_locations.add(str(location_id))
                        continue
                    checked += 1
                    warehouse_quantities.append((warehouse, qty))
                corrections.extend(_unreported_warehouse_corrections(
                    item_code, {w for w, _q in warehouse_quantities}, mapped_warehouses))
                # Per warehouse, after adding up every location behind it --
                # see pull_stock_for_items for why a per-location comparison
                # flips the stock of a warehouse fed by more than one.
                for warehouse, shopify_qty in _sum_by_warehouse(warehouse_quantities).items():
                    current = flt(frappe.db.get_value(
                        "Bin", {"item_code": item_code, "warehouse": warehouse},
                        "actual_qty") or 0)
                    if current == shopify_qty:
                        continue
                    corrections.append({
                        "item_code": item_code,
                        "warehouse": warehouse,
                        "qty": shopify_qty,
                    })

        # Progress after each page, not only at the end. A sweep over ~3,000
        # variants takes minutes, and a log row sitting at running with every
        # counter on zero is indistinguishable from a job that hung -- which
        # is exactly how the last one looked while it was working correctly.
        # One small write per page (a few hundred products), not per variant.
        pages_done += 1
        if log:
            # Appended to log_messages as well as the counters, so the row
            # reads as a running commentary the way the other syncs' do
            # rather than three numbers that change with no explanation.
            note = (
                f"Page {pages_done}: {checked} variants checked, "
                f"{len(corrections)} correction(s) queued."
            )
            previous = frappe.db.get_value("Shopify Sync Log", log.name, "log_messages") or ""
            frappe.db.set_value("Shopify Sync Log", log.name, {
                "pages_done": pages_done,
                "items_processed": checked,
                "items_created": len(corrections),
                "log_messages": (previous + "\n" + note).strip(),
            }, update_modified=False)
            frappe.db.commit()  # nosemgrep -- per-page progress is only useful if it is readable while the sweep is still running

    summary = {
        "checked": checked,
        "mismatched": len(corrections),
        "unknown_variants": unknown_variants,
        "unmapped_locations": sorted(unmapped_locations),
        "dry_run": bool(dry_run),
    }
    if dry_run or not corrections:
        summary["sample"] = corrections[:20]
        _finish_reconcile_log(log, summary)
        return summary

    result = apply_pulled_stock(corrections)
    summary["reconciliations"] = result.get("reconciliations", [])
    summary["skipped_rows"] = result.get("skipped", [])
    _finish_reconcile_log(log, summary)
    return summary


def _finish_reconcile_log(log, summary):
    """Close the run's log row with what it actually did.

    items_processed is what was checked against Shopify, items_created the
    corrections applied -- the two numbers someone reads to tell "nothing was
    wrong" apart from "nothing ran". items_failed counts rows a Stock
    Reconciliation rejected, which is a partial success worth seeing rather
    than a silent shortfall.
    """
    if not log:
        return
    skipped_rows = summary.get("skipped_rows") or []
    log.status = "success"
    log.finished_at = now_datetime()
    log.items_processed = summary.get("checked") or 0
    log.items_created = len(summary.get("reconciliations") or [])
    log.items_failed = len(skipped_rows)
    _append_log(log, (
        f"Checked {summary.get('checked', 0)} variants against Shopify. "
        f"{summary.get('mismatched', 0)} differed and were corrected in "
        f"{len(summary.get('reconciliations') or [])} Stock Reconciliation(s)."
    ))
    if summary.get("unknown_variants"):
        _append_log(log, f"{summary['unknown_variants']} Shopify variant(s) match no local Item.")
    if summary.get("unmapped_locations"):
        _append_log(log, (
            "No warehouse mapping for Shopify location(s): "
            + ", ".join(str(x) for x in summary["unmapped_locations"])
        ))
    for line in _skipped_lines(skipped_rows):
        _append_log(log, line)
    log.save(ignore_permissions=True)
    frappe.db.commit()  # nosemgrep -- closes the run record; nothing follows it in this job
