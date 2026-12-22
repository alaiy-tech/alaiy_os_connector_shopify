import frappe
from frappe.utils import now_datetime, add_to_date, get_datetime

from alaiy_os_connector_shopify import connections

_INTERVAL_MINUTES = {
    "5 min": 5,
    "15 min": 15,
    "30 min": 30,
    "60 min": 60,
}

_TOKEN_REFRESH_INTERVAL_MINUTES = {
    "6 hours": 6 * 60,
    "12 hours": 12 * 60,
    "24 hours": 24 * 60,
}


def check_and_enqueue():
    """
    Called every minute by the Frappe scheduler.
    Checks whether the inventory push or a proactive token refresh is due.

    Split in two, because the two halves are due for different sets of stores.
    The inventory push and webhook registration are ERPNext-side work and only
    concern the enabled store; keeping an access token alive concerns every
    store the bench holds credentials for, including the self-serve
    connections that are deliberately never enabled and would otherwise have
    their tokens quietly expire.
    """
    if not frappe.db.exists("DocType", "Shopify Sync Log"):
        return

    for name in connections.connected_names():
        settings = frappe.get_cached_doc(connections.DOCTYPE, name)
        try:
            _maybe_refresh_token(settings)
        except Exception:
            frappe.log_error(
                title=f"Shopify: token refresh check failed ({name})"[:140],
                message=frappe.get_traceback(),
            )

    # Once per enabled store rather than once for "the" enabled store. Each
    # store's failure is logged against that store and the rest still run --
    # one seller's expired token or unreachable shop must not stop everybody
    # else's inventory push, which is exactly what a single shared pass would
    # have done.
    connections.for_each("inventory and webhook check", _check_one_store)


def _check_one_store(name):
    settings = frappe.get_cached_doc(connections.DOCTYPE, name)

    # Each stage is independent and must not be able to take the others down.
    # Confirmed live: a site ran for days with ZERO webhooks registered while
    # this job completed every minute -- the webhook self-heal is last, so
    # anything raising above it silently skipped the one check whose whole
    # purpose is to recover from a failure. Calling the same function by hand
    # registered all 17 topics immediately.
    #
    # The token refresh that used to sit here is now the per-connection loop
    # in check_and_enqueue, which carries its own isolation: it has to run for
    # every store holding credentials, not only the enabled ones.
    if (settings.sh_inventory_sync_direction or "") == "Alaiy OS → Shopify (two-way)":
        try:
            _maybe_enqueue_inventory(
                settings.sh_inventory_sync_interval or "Disabled", settings
            )
        except Exception:
            frappe.log_error(
                title=f"Shopify: inventory enqueue check failed ({name})"[:140],
                message=frappe.get_traceback())

    # Pulling in is never gated on Inventory Sync Direction the way pushing
    # out is -- a store left at the "Shopify -> Alaiy OS only" default (or
    # any other direction) should still get this on its own interval, not
    # just the once-daily scheduled sweep and the webhook.
    try:
        _maybe_enqueue_inventory_pull(
            settings.sh_inventory_pull_interval or "Disabled", settings
        )
    except Exception:
        frappe.log_error(
            title=f"Shopify: inventory pull enqueue check failed ({name})"[:140],
            message=frappe.get_traceback())

    _maybe_ensure_webhooks(settings)


def _maybe_ensure_webhooks(settings):
    """
    Self-healing check for webhook registration, which otherwise only
    ever runs once automatically (on Shopify Connection.is_enabled
    flipping on) with no retry if that single attempt fails -- confirmed
    in production: it failed because the Shop URL field wasn't filled in
    yet at that exact instant, and inbound sync then silently never
    worked. One read-only list query per minute is cheap; the create
    calls only fire for genuinely missing topics.
    """
    if not settings.sh_shop_url or not settings.sh_access_token:
        return
    from alaiy_os_connector_shopify.shopify.webhooks import ensure_webhooks_registered
    try:
        ensure_webhooks_registered(settings)
    except Exception:
        frappe.log_error(
            title="Shopify: webhook self-heal check failed",
            message=frappe.get_traceback(),
        )


def _maybe_refresh_token(settings):
    """
    Proactively mint a fresh access token on the configured interval, so a
    sync never has to hit (and recover from) an expired-token 401 first --
    ShopifyGraphQLClient's own retry-on-401 already guarantees correctness,
    this just avoids the wasted failed request.

    A store connected through Connect to Shopify has a token that expires after an hour and no
    interval setting: it is refreshed once it is within ten minutes of expiring.
    """
    if settings.get("sh_auth_method") == "OAuth":
        expires_at = settings.sh_token_expires_at
        if expires_at and get_datetime(expires_at) > add_to_date(now_datetime(), minutes=10, as_datetime=True):
            return
        if not expires_at:
            return  # a permanent token from before the change: nothing to refresh
        from alaiy_os_connector_shopify.shopify.auth import refresh_and_store_access_token
        try:
            refresh_and_store_access_token(settings)
        except Exception:
            frappe.log_error(
                title=f"Shopify: scheduled token refresh failed ({settings.name})"[:140],
                message=frappe.get_traceback(),
            )
        return

    interval_minutes = _TOKEN_REFRESH_INTERVAL_MINUTES.get(
        settings.sh_token_refresh_interval or "Disabled")
    if not interval_minutes:
        return
    if not settings.sh_client_id or not settings.sh_client_secret:
        return

    if settings.sh_token_refreshed_at:
        # as_datetime, because add_to_date returns a STRING by default and
        # comparing that to now_datetime() raises TypeError. Confirmed live:
        # this threw every minute for days, and since it ran before the
        # webhook self-heal in check_and_enqueue, it took that with it -- the
        # site sat with zero webhook subscriptions registered while the job
        # itself reported Complete on every run.
        due_at = add_to_date(get_datetime(settings.sh_token_refreshed_at),
                             minutes=interval_minutes, as_datetime=True)
        if now_datetime() < due_at:
            return

    from alaiy_os_connector_shopify.shopify.auth import refresh_and_store_access_token
    try:
        refresh_and_store_access_token(settings)
    except Exception:
        frappe.log_error(
            title=f"Shopify: scheduled token refresh failed ({settings.name})"[:140],
            message=frappe.get_traceback(),
        )


def _maybe_enqueue_inventory(interval_setting, settings):
    interval_minutes = _INTERVAL_MINUTES.get(interval_setting)
    if not interval_minutes:
        return

    now = now_datetime()

    # Both reads are scoped to this store. Bench-wide, another store's run
    # would look like this one's and the push would never come due.
    running = frappe.db.get_value(
        "Shopify Sync Log",
        {"sync_type": "inventory", "status": "running", "connection": settings.name},
        "started_at",
        order_by="started_at desc",
    )
    if running:
        elapsed = (now - running).total_seconds()
        if elapsed < 1800:
            return

    last_success = frappe.db.get_value(
        "Shopify Sync Log",
        {"sync_type": "inventory", "status": "success", "connection": settings.name},
        "started_at",
        order_by="started_at desc",
    )
    if last_success:
        # Same as_datetime requirement as _maybe_refresh_token: add_to_date
        # returns a string by default, and comparing it to a datetime raises.
        due_at = add_to_date(get_datetime(last_success), minutes=interval_minutes,
                             as_datetime=True)
        if now < due_at:
            return

    frappe.enqueue(
        "alaiy_os_connector_shopify.shopify.inventory_sync.run_inventory_push",
        queue="long",
        timeout=3600,
        trigger="scheduled",
        connection=settings.name,
    )


def _maybe_enqueue_inventory_pull(interval_setting, settings):
    """Same shape as _maybe_enqueue_inventory, but for the pull leg. Runs
    regardless of Inventory Sync Direction -- pulling in stays available even
    on a store never configured to push out.

    The "running" check reads BOTH "inventory" and "inventory_pull" log
    types: push and pull write the same Bins and must never overlap, so a
    push in progress must hold pull off too, same as reconcile_inventory_
    from_shopify's own has_active_sync("inventory") guard. "last success",
    though, reads only "inventory_pull" -- pull's own interval must not be
    thrown off by a push finishing recently.
    """
    interval_minutes = _INTERVAL_MINUTES.get(interval_setting)
    if not interval_minutes:
        return

    now = now_datetime()

    running = frappe.db.get_value(
        "Shopify Sync Log",
        {"sync_type": ["in", ["inventory", "inventory_pull"]], "status": "running",
         "connection": settings.name},
        "started_at",
        order_by="started_at desc",
    )
    if running:
        elapsed = (now - running).total_seconds()
        if elapsed < 1800:
            return

    last_success = frappe.db.get_value(
        "Shopify Sync Log",
        {"sync_type": "inventory_pull", "status": "success", "connection": settings.name},
        "started_at",
        order_by="started_at desc",
    )
    if last_success:
        due_at = add_to_date(get_datetime(last_success), minutes=interval_minutes,
                             as_datetime=True)
        if now < due_at:
            return

    # Local-first: asks Shopify only about items already linked here, not a
    # full catalogue walk -- what an interval this frequent should cost. The
    # once-daily full sweep (enqueue_reconcile_inventory) stays the backstop
    # that also catches a stale/missing link this can't.
    frappe.enqueue(
        "alaiy_os_connector_shopify.shopify.inventory_sync.scheduled_pull_linked_items",
        queue="long",
        timeout=1800,
        trigger="scheduled",
        connection=settings.name,
    )


# ── Scheduled fan-out wrappers ────────────────────────────────────────────
#
# The cache syncs below are whitelisted endpoints as well as scheduled jobs,
# and the two callers mean different things by "no connection". From the desk
# it means "my store", which connections.resolve answers. From the scheduler
# it means "every store", and resolving there would sync one seller's tags and
# silently leave everyone else's stale.
#
# Rather than overload the endpoints, hooks.py points at these.


def scheduled_sync_tags():
    """Daily tag cache refresh, once per enabled store."""
    from alaiy_os_connector_shopify.shopify.product.tags import sync_shopify_tags

    connections.for_each("tag cache", lambda name: sync_shopify_tags(connection=name))


def scheduled_sync_collections():
    """Daily collection cache refresh, once per enabled store."""
    from alaiy_os_connector_shopify.shopify.product.collections import (
        sync_shopify_collections,
    )

    connections.for_each(
        "collection cache",
        lambda name: sync_shopify_collections(trigger="scheduled", connection=name),
    )


def scheduled_sync_locations():
    """Daily location cache refresh, once per enabled store."""
    from alaiy_os_connector_shopify.shopify.inventory_sync import sync_shopify_locations

    connections.for_each(
        "location cache",
        lambda name: sync_shopify_locations(trigger="scheduled", connection=name),
    )


def scheduled_inventory_pull():
    """The five-minute pull leg, once per enabled store."""
    from alaiy_os_connector_shopify.shopify.inventory_sync import run_inventory_pull

    connections.for_each(
        "inventory pull",
        lambda name: run_inventory_pull(trigger="scheduled", connection=name),
    )
