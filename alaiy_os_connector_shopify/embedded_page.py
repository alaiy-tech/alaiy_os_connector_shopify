"""Serves /shopify-app, the app's page inside the Shopify admin.

A renderer of its own, not a plain page, because only it can set the header that lets Shopify's admin frame
the page; the framework's other pages are not frameable. It answers only on a site that has the Shopify app's
credentials configured, so every other site keeps answering 404 for this path.
"""

import frappe
from frappe.website.page_renderers.base_renderer import BaseRenderer

from alaiy_os_connector_shopify.shopify.oauth import _app_client_id, oauth_configured

FRAME_ANCESTORS = "frame-ancestors https://admin.shopify.com https://*.myshopify.com"


class ShopifyAppPage(BaseRenderer):
    def can_render(self):
        return self.path == "shopify-app" and oauth_configured()

    def render(self):
        # A template shipped with this app, or with an app that names its own through the hook; the one value it receives is the app's public key from the site
        # configuration, which the template escapes.
        html = frappe.render_template(  # nosemgrep: frapsec-ssti -- template path comes from installed code, no user input reaches it
            (frappe.get_hooks("shopify_app_template") or ["alaiy_os_connector_shopify/templates/shopify_app.html"])[-1], {"client_id": _app_client_id()}
        )
        return self.build_response(html, headers={"Content-Security-Policy": FRAME_ANCESTORS})
