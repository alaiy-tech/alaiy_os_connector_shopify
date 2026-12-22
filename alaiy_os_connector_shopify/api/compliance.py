"""
Shopify's mandatory privacy webhooks, and the app-uninstalled notice.

Every public app must answer three topics: customers/data_request (a customer asks a store for
the data held about them), customers/redact (a customer asks for it to be erased) and
shop/redact (sent 48 hours after a store uninstalls, when the store's data is to be erased).
They are declared in the app's configuration file, not registered per store, so they reach this
one endpoint for every store that installed the app, signed with the app's own secret.

A delivery whose signature does not verify is answered 401. A verified one is answered 200 at
once and handled in the background. Shopify gives a store 30 days to act on a request, so each
request is written down as a task for the people who run the site: what to find and erase in
the accounting records depends on what the law requires the books to keep, which is a decision
for a person and not something to settle in code.
"""

import base64
import hashlib
import hmac
import json

import frappe
from frappe.utils.password import remove_encrypted_password

from alaiy_os_connector_shopify import connections

PRIVACY_TOPICS = ("customers/data_request", "customers/redact", "shop/redact")
UNINSTALL_TOPIC = "app/uninstalled"


def _signature_is_valid(raw_body: bytes, received: str) -> bool:
    """The HMAC of the raw body under the app's client secret. Fails closed: no secret
    configured, or no signature sent, is never valid."""
    secret = (frappe.conf.get("shopify_oauth_client_secret") or "").strip()
    if not secret or not received:
        return False
    digest = base64.b64encode(hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).digest())
    return hmac.compare_digest(digest.decode("utf-8"), received)


@frappe.whitelist(allow_guest=True)  # nosemgrep: frapsec-guest-accessible -- Shopify calls it with no session; the HMAC of the raw body under the app secret is the authentication, it is checked before anything else, and it fails closed
def receive():
    request = frappe.request
    topic = request.headers.get("X-Shopify-Topic", "")
    raw_body = request.data

    if not _signature_is_valid(raw_body, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        # The framework answers with the status in http_status_code; any other key is only added to the JSON body, and
        # Shopify's check reads the HTTP status.
        frappe.response["http_status_code"] = 401
        return {"ok": False, "reason": "signature not valid"}

    if topic not in PRIVACY_TOPICS and topic != UNINSTALL_TOPIC:
        return {"ok": True, "ignored": topic}

    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        # Signed but unreadable: nothing to act on, and a retry would send the same bytes.
        return {"ok": True, "ignored": "unreadable body"}

    frappe.enqueue(
        "alaiy_os_connector_shopify.api.compliance.handle",
        queue="short",
        timeout=300,
        topic=topic,
        shop=request.headers.get("X-Shopify-Shop-Domain", "") or payload.get("shop_domain", ""),
        payload=payload,
    )
    return {"ok": True}


def handle(topic: str, shop: str, payload: dict) -> None:
    """Runs as a background job, which commits when it returns and rolls back if it raises: nothing below
    commits by hand."""
    connection = connections.by_shop(shop) if shop else None
    if topic == UNINSTALL_TOPIC:
        _handle_uninstall(connection)
    else:
        _write_task(topic, shop, payload, connection)


def _handle_uninstall(connection) -> None:
    """The seller removed the app: its token is gone, so stop syncing and say why."""
    if connection is None:
        return
    # Shopify revokes the token. Keeping it would make a reinstall look connected and skip the new exchange.
    remove_encrypted_password(connection.doctype, connection.name, "sh_access_token")
    connection.db_set(
        {
            "sh_access_token": "",
            "is_enabled": 0,
            "last_status": "error",
            "last_status_message": "The app was uninstalled in Shopify. Reconnect the store to resume."[:140],
        },
        update_modified=False,
    )


_TASK_TEXT = {
    "customers/data_request": "A customer asked a store for the data held about them. Find it, and send it to the store owner.",
    "customers/redact": "A customer asked for their data to be erased. Erase or anonymise it where the law allows; keep what the accounting records must keep.",
    "shop/redact": "A store uninstalled the app and its data is to be erased. Erase or anonymise it within 30 days, except what the accounting records must keep.",
}


def _write_task(topic: str, shop: str, payload: dict, connection) -> None:
    """A task for the site's administrators, with the ids Shopify sent and no personal details."""
    customer = payload.get("customer") or {}
    lines = [
        _TASK_TEXT[topic],
        f"Store: {shop or 'unknown'}",
        f"Shopify request id: {(payload.get('data_request') or {}).get('id', '-')}",
        f"Customer id: {customer.get('id', '-')}",
        f"Order ids: {', '.join(str(i) for i in (payload.get('orders_requested') or payload.get('orders_to_redact') or [])) or '-'}",
        "Shopify allows 30 days to act.",
    ]
    task = {
        "doctype": "ToDo",
        "allocated_to": "Administrator",
        "priority": "High",
        "description": "<br>".join(lines),
    }
    if connection is not None:
        task["reference_type"] = "Shopify Connection"
        task["reference_name"] = connection.name
    # The job runs as the guest that Shopify's request was, who may not create a ToDo. The request was verified
    # against the app secret, and the task carries ids only, assigned to the administrator.
    frappe.get_doc(task).insert(ignore_permissions=True)  # nosemgrep: frapsec-ignore-permissions -- background job for a signature-verified webhook, see above
