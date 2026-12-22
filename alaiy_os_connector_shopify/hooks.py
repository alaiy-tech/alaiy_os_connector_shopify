app_name = "alaiy_os_connector_shopify"
app_title = "Alaiy OS Connector Shopify"
app_publisher = "Alaiy OS"
app_description = "Shopify sales channel connector for AlaiyOS"
app_email = "dev@alaiy.com"
app_license = "MIT"

required_apps = ["alaiy_os", "erpnext"]

# One function rather than a list, because the things it does are ordered: the
# roles exist before the doctype permissions referencing them mean anything, and
# the OS Connector Registry row exists before anything can Link to it -- which now
# includes the agent's tool rows, written by alaiy_os_agents on its own migrate.
# See setup/install.after_migrate.
after_install = "alaiy_os_connector_shopify.setup.install.after_install"

after_migrate = "alaiy_os_connector_shopify.setup.install.after_migrate"

# Drops this connector's OS Agent Registry row and the listing agent's custom
# field. Run history (OS Agent Run) and the is_enriched column are deliberately
# left behind; see the functions themselves.
#
# alaiy_os_agents writes that row now but cannot clean this case up: its
# `registry.unregister` fires when *it* is uninstalled, not when a connector is,
# and its `registry.sync` upserts what the hooks declare without pruning what they
# have stopped declaring. So the hook stays here.
before_uninstall = [
    "alaiy_os_connector_shopify.setup.install.unregister_agent",
    "alaiy_os_connector_shopify.setup.install.remove_listing_custom_fields",
]

# Shopify as the channel-agnostic listing agent in alaiy_os_agents sees it: its
# fields, its rules, its validator, and how to read and write a listing. That
# agent owns the run and the desk surfaces; this app owns the channel knowledge.
listing_channels = ["alaiy_os_connector_shopify.listing.channel.channel"]

# The Shopify question-answering agent, as alaiy_os_agents builds it. This app
# used to build it itself: agent_export.py (then pack_meta.py) named a model and a
# turn budget, carried its own prompt, and setup/install.py upserted an OS Agent
# Registry row on every migrate. None of that was Shopify knowledge -- what
# Shopify can be asked is, which model answers and in what shape is a decision
# about the product, and three connectors answering it separately is three prompts
# drifting apart.
#
# So this exports what only this app knows -- a description, the tools, and the
# Shopify facts that govern how their answers are read -- and that app builds the
# agent around it. Same direction as `listing_channels` above, and not in
# required_apps for the same reason: without the agent app the hook is simply
# never read.
connector_agents = ["alaiy_os_connector_shopify.agent_export.export"]

before_request = [
    "alaiy_os_connector_shopify.shopify.order_push.snapshot_before_update_child_qty_rate"
]

alaiy_os_sidebar_log_items = [
    {
        "link_type": "DocType",
        "link_to": "Shopify Sync Log",
        "label": "Shopify Logs",
        "icon": "activity",
    }
]

# Extra rows under this connector's own top-level sidebar section (Dashboard
# is always added automatically by alaiy_os).
alaiy_os_sidebar_connector_items = [
    {
        "connector_id": "shopify",
        "link_type": "DocType",
        "link_to": "Shopify Product Listing",
        "label": "Listings",
        "icon": "list",
    },
    {
        "connector_id": "shopify",
        "link_type": "DocType",
        "link_to": "Shopify Category",
        "label": "Categories",
        "icon": "layers",
    },
    {
        "connector_id": "shopify",
        "link_type": "DocType",
        "link_to": "Shopify Collection",
        "label": "Collections",
        "icon": "folder",
    },
    {
        "connector_id": "shopify",
        "link_type": "DocType",
        "link_to": "Shopify Location",
        "label": "Locations",
        "icon": "map-pin",
    },
    {
        "connector_id": "shopify",
        "link_type": "DocType",
        "link_to": "Shopify Tag",
        "label": "Tags",
        "icon": "tag",
    },
]

scheduler_events = {
    "cron": {
        "* * * * *": [
            "alaiy_os_connector_shopify.shopify.sync_jobs.check_and_enqueue"
        ],
        # Order and shipment state that Shopify does not reliably announce.
        # Both of these correct real divergence rather than refreshing a
        # cosmetic field, so an hour of being wrong is too long: a cancelled
        # order still reads open here (and stays invoiceable and shippable),
        # and a delivered parcel a supplier cannot invoice against.
        #
        # sync_order_status exists because the orders/* webhooks are not a
        # guarantee -- a cancel can lose a write race to a concurrent
        # orders/updated, and handle_order_webhook answers 200 regardless, so
        # Shopify never redelivers and a failed cancel is permanent. Confirmed
        # live: an order sat Completed for hours against a Shopify order that
        # had been cancelled.
        "*/5 * * * *": [
            "alaiy_os_connector_shopify.shopify.order.delivery_status.sync_order_status",
            "alaiy_os_connector_shopify.shopify.order.delivery_status.sync_delivery_status",
            # Drain queued inventory_levels/update quantities. Hourly was too
            # slow to be honest about stock: a webhook arriving seconds after a
            # tick waited most of an hour to apply, so anyone looking in
            # between saw a quantity Shopify had already moved on from.
            # Confirmed live -- a webhook carrying 484 landed 12 seconds after
            # a run that had just written 482, and the portal showed 482 for
            # the rest of the hour.
            #
            # Cheap to run often: it only reads a queue table and does nothing
            # at all when that queue is empty.
            "alaiy_os_connector_shopify.shopify.inventory_sync.run_inventory_pull",
            # Re-attempt outbound pushes that failed transiently. The retry
            # queue existed with backoff and a dead-letter state but nothing
            # ever drained it, so a failed fulfillment or cancel push was a
            # single Error Log line and no second attempt. Same five-minute
            # tick as the reconcilers above and just as cheap: it reads one
            # table and does nothing when that table is empty.
            "alaiy_os_connector_shopify.shopify.sync_engine.retry_worker.drain",
        ],
    },
    "hourly": [
        # Refunds land overwhelmingly on delivered, Completed orders, which
        # sync_order_status deliberately never asks about -- its job is to
        # close orders still open. A refund with no webhook therefore left
        # the order reading paid forever and never reached the admin Returns
        # page, which keys off sh_financial_status. Hourly rather than every
        # five minutes: the refund webhook is still the fast path, and this
        # only has to catch what it missed.
        "alaiy_os_connector_shopify.shopify.order.delivery_status.sync_refund_status",
        "alaiy_os_connector_shopify.shopify.product_sync.push_changed_items_only",
        # Adds a missing Item index in the background, one at a time, when the Item table is quiet. Does
        # nothing once all four exist. See setup/item_indexes.py for why it is not done at install.
        "alaiy_os_connector_shopify.setup.item_indexes.enqueue_build",
    ],
    "daily": [
        "alaiy_os_connector_shopify.shopify.sync_jobs.scheduled_sync_tags",
        "alaiy_os_connector_shopify.shopify.sync_jobs.scheduled_sync_collections",
        "alaiy_os_connector_shopify.shopify.sync_jobs.scheduled_sync_locations",
        # Full inventory sweep, the backstop under the webhook. A dropped
        # webhook (or one that arrived while the connector was disabled)
        # otherwise leaves local stock silently wrong forever, since nothing
        # else ever re-asks Shopify. Daily, not hourly: the webhook is the
        # fast path, this only catches what it missed.
        # Enqueued rather than run inline: a scheduled_events entry executes in
        # the scheduler's own worker on a 300s death penalty, and a full
        # catalogue sweep cannot finish in that. Confirmed live -- every daily
        # run died with JobTimeoutException having written nothing, so the one
        # backstop under the webhook never actually ran.
        "alaiy_os_connector_shopify.shopify.inventory_sync.enqueue_reconcile_inventory",
    ],
    # Shopify's Standard Product Taxonomy is a fixed, versioned reference
    # tree Shopify itself only revises a couple of times a year -- confirmed
    # live, a daily run re-walked the entire ~14,600-node tree from scratch
    # every single day (no change-detection short-circuit exists in
    # fetch_shopify_taxonomy) for a tree that was already fully synced.
    # Weekly is still far more often than the tree actually changes.
    "weekly": [
        "alaiy_os_connector_shopify.shopify.product_sync.scheduled_fetch_shopify_taxonomy",
    ],
}

# The app's page inside the Shopify admin.
page_renderer = ["alaiy_os_connector_shopify.embedded_page.ShopifyAppPage"]

doc_events = {
    "Item": {
        # Item saves NO LONGER push to Shopify -- the Shopify Product Listing
        # is the push trigger and enable gate now (see product.listing_hooks).
        # Only tags/collections/UOM validation (Item-level concepts) stay here.
        # UOM dedupe has to run BEFORE the doctype's own validate(), not with
        # the other hooks after it. Frappe runs Item.validate() first, so
        # ERPNext's validate_conversion_factor threw "Unit of Measure ...
        # entered more than once" and the heal registered on `validate` never
        # got a turn -- it only ever appeared to work because the import path
        # calls it explicitly before saving.
        #
        # Measured live: 1,860 of 3,517 items carry a duplicated UOM row, so
        # over half the catalogue could not be saved from Desk or the supplier
        # portal at all, including editing a title or description.
        "before_validate": [
            "alaiy_os_connector_shopify.shopify.product_sync.validate_item_uoms",
        ],
        "validate": [
            "alaiy_os_connector_shopify.shopify.product_sync.resolve_shopify_category_gid",
            "alaiy_os_connector_shopify.shopify.product_sync.copy_template_tags_to_variant",
            "alaiy_os_connector_shopify.shopify.product_sync.copy_template_collections_to_variant",
        ],
        # Data-upkeep only (never a direct push): keep a desk-added/deleted
        # variant in sync with its template's Listing, which then pushes.
        # ensure_listing_for_new_item gives every new TEMPLATE Item a
        # disabled Listing straight away (no-op for a variant).
        "after_insert": [
            "alaiy_os_connector_shopify.shopify.product_sync.ensure_listing_for_new_item",
            "alaiy_os_connector_shopify.shopify.product.listing_hooks.sync_new_variant_to_listing",
        ],
        "on_trash": "alaiy_os_connector_shopify.shopify.product.listing_hooks.remove_variant_from_listing",
    },
    # Enabling the connector has to backfill the Listings that
    # ensure_listing_for_new_item skipped while it was off.
    "Shopify Connection": {
        "on_update": [
            "alaiy_os_connector_shopify.shopify.product.item_hooks.backfill_listings_on_enable",
            # Client-site code we don't fully control still reads the retired
            # Shopify Connector Settings Single directly. Keep tabSingles for
            # it in step with whichever connection is enabled so that reads
            # via frappe.db.get_single_value keep working -- see
            # shopify_connector_settings.py's docstring.
            "alaiy_os_connector_shopify.alaiy_os_connector_shopify.doctype.shopify_connector_settings.shopify_connector_settings.sync_legacy_settings_mirror",
        ],
    },
    "Shopify Product Listing": {
        "on_update": "alaiy_os_connector_shopify.shopify.product.listing_hooks.on_listing_update",
        "on_trash": "alaiy_os_connector_shopify.shopify.product.listing_hooks.on_listing_trash",
    },
    "Shopify Collection": {
        "on_update": "alaiy_os_connector_shopify.shopify.product_sync.on_shopify_collection_update",
        "on_trash": "alaiy_os_connector_shopify.shopify.product_sync.on_shopify_collection_trash",
    },
    "Sales Order": {
        "validate": "alaiy_os_connector_shopify.shopify.order_push.on_sales_order_validate",
        "on_submit": "alaiy_os_connector_shopify.shopify.order_push.on_sales_order_submit",
        "on_update": "alaiy_os_connector_shopify.shopify.order_push.on_sales_order_update",
        # Editing line items on an ALREADY-submitted Sales Order (Alaiy OS's
        # "Update Items" flow) fires on_update_after_submit, not on_update --
        # without this, item removal on a submitted/paid order silently
        # never reached our handler at all (confirmed live: zero Error Log
        # entries because the code never even ran).
        "on_update_after_submit": "alaiy_os_connector_shopify.shopify.order_push.on_sales_order_update",
        "on_cancel": "alaiy_os_connector_shopify.shopify.order_push.on_sales_order_cancel",
    },
    "Sales Invoice": {
        "on_submit": "alaiy_os_connector_shopify.shopify.order_sync.on_sales_invoice_submit",
    },
    "Delivery Note": {
        "before_insert": "alaiy_os_connector_shopify.shopify.order.delivery_notes.set_connection_from_sales_order",
        "on_submit": "alaiy_os_connector_shopify.shopify.order.fulfillment_push.on_delivery_note_submit",
        "on_update_after_submit": "alaiy_os_connector_shopify.shopify.order.fulfillment_push.on_delivery_note_update_after_submit",
        "on_cancel": "alaiy_os_connector_shopify.shopify.order.fulfillment_push.on_delivery_note_cancel",
    },
}

doctype_list_js = {
    "Sales Order": "public/js/sales_order_list.js",
    "Shopify Product Listing": "public/js/shopify_product_listing_list.js",
}

doctype_js = {
    "Item": "public/js/item.js",
    "Shopify Product Listing": "public/js/shopify_product_listing.js",
}
