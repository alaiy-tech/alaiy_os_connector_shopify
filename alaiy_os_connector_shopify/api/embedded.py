"""The page the seller sees inside the Shopify admin (served by embedded_page.ShopifyAppPage)."""

import frappe
from frappe import _
from frappe.utils.synchronization import filelock

from alaiy_os_connector_shopify import connections
from alaiy_os_connector_shopify.shopify import oauth
from alaiy_os_connector_shopify.shopify.id_token import verify_id_token


def _install(shop: str, id_token: str):
    """Keep this store's access token. A store installed from Shopify arrives here with only an ID token, so it is
    traded for the store's expiring offline token, as the install's own first step. Idempotent: a store already
    holding a working connection is returned as it is, and a second page load racing the first waits for it."""
    with filelock("shopify_install_" + shop.replace(".", "_")):
        connection = connections.by_shop(shop)
        if connection and connection.is_connected():
            return connection
        try:
            token = oauth.exchange_id_token(shop, id_token)
            identity = oauth.fetch_shop_identity(shop, token["access_token"])
            return oauth.upsert_oauth_connection(
                shop,
                token["access_token"],
                identity.get("id") or "",
                scope=token["scope"],
                label=identity.get("name") or None,
                expires_in=token["expires_in"],
                refresh_token=token["refresh_token"],
            )
        except Exception:
            frappe.log_error(title="Shopify install from the admin failed", message=frappe.get_traceback())
            frappe.throw(_("We could not finish setting up the app. Reload this page from your Shopify admin."))


# allow_guest: the request comes from inside Shopify's admin with no session on this site. The ID token in the body
# is what identifies the caller, and it is sent in the body because an Authorization header would be read by the
# framework as an API login. A POST, so the answer is never cached.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: frapsec-guest-accessible -- verify_id_token below rejects anything but a current ID token signed with the app secret; it returns only the shop the token names and a boolean
def open_app(id_token: str = None):
    """What the seller sees when the app opens in their admin: the store is installed (its access token kept on
    the first open) and connected. Only ever about the store the ID token names."""
    shop = verify_id_token(id_token)
    connection = _install(shop, id_token)
    return {"shop": shop, "connected": True, "open_url": _open_url(shop, connection)}


def _open_url(shop: str, connection) -> str:
    """Where this store's seller carries on, if an app built on the connector names a place
    through the `shopify_app_open_url` hook. Blank otherwise."""
    hooks = frappe.get_hooks("shopify_app_open_url")
    return frappe.get_attr(hooks[-1])(shop, connection) if hooks else ""
