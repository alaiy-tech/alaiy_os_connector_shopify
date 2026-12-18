"""Shopify ID tokens: the proof that a request comes from a signed-in Shopify user.

App Bridge hands the embedded page a short-lived JWT; the page sends it to this site, which must check it
before trusting the store it names. The check is the one Shopify documents: HS256 signature with the app's
client secret, then the expiry, not-before, audience, issuer and destination claims.
"""

import re

import frappe
import jwt
from frappe import _

from alaiy_os_connector_shopify.shopify.oauth import _SHOP_DOMAIN_RE, _app_client_id, _app_client_secret

# Clock drift between Shopify's servers and this one.
LEEWAY_SECONDS = 10


def verify_id_token(token: str) -> str:
    """The store (a bare myshopify.com host) the token was issued for, or a 401."""
    client_id, secret = _app_client_id(), _app_client_secret()
    if not (token and client_id and secret):
        raise frappe.AuthenticationError(_("Open this app from your Shopify admin."))
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=client_id,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "nbf", "aud", "iss", "dest"]},
        )
    except jwt.PyJWTError:
        raise frappe.AuthenticationError(_("Open this app from your Shopify admin.")) from None

    shop = str(claims["dest"]).removeprefix("https://")
    # The destination decides which store's data is read, so it must be a store host and nothing else, and the
    # issuer must be that same store's admin.
    if not re.match(_SHOP_DOMAIN_RE, shop) or claims["iss"] != f"https://{shop}/admin":
        raise frappe.AuthenticationError(_("Open this app from your Shopify admin."))
    return shop
