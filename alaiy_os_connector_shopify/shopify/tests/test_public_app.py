"""The public app: expiring tokens that refresh, and the privacy webhooks.

Needs a site:
    bench --site <site> run-tests --module alaiy_os_connector_shopify.shopify.tests.test_public_app
"""

import base64
import hashlib
import hmac
import json
import unittest
from unittest import mock

import frappe
from frappe.utils import add_to_date, now_datetime

from alaiy_os_connector_shopify.api import compliance
from alaiy_os_connector_shopify.shopify import auth, oauth, sync_jobs

SECRET = "app-secret-for-tests"


def _signed(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def _conf(**values):
    return mock.patch.object(frappe, "conf", frappe._dict(values))


def _response(status=200, body=None):
    return mock.Mock(status_code=status, json=mock.Mock(return_value=body or {}))


class TestExpiringTokens(unittest.TestCase):
    def test_the_code_exchange_asks_for_an_expiring_token_when_the_site_serves_a_public_app(self):
        reply = _response(200, {"access_token": "a", "scope": "read_products", "expires_in": 3600, "refresh_token": "r"})
        with _conf(shopify_oauth_client_id="id", shopify_oauth_client_secret=SECRET, shopify_oauth_expiring=1), \
                mock.patch.object(oauth.requests, "post", return_value=reply) as post:
            result = oauth.exchange_code_for_token("shop.myshopify.com", "code")
        self.assertEqual(post.call_args.kwargs["json"]["expiring"], 1)
        self.assertEqual((result["access_token"], result["expires_in"], result["refresh_token"]), ("a", 3600, "r"))

    def test_the_code_exchange_is_unchanged_on_a_site_that_does_not_serve_a_public_app(self):
        reply = _response(200, {"access_token": "a", "scope": "read_products"})
        with _conf(shopify_oauth_client_id="id", shopify_oauth_client_secret=SECRET), \
                mock.patch.object(oauth.requests, "post", return_value=reply) as post:
            result = oauth.exchange_code_for_token("shop.myshopify.com", "code")
        self.assertEqual(post.call_args.kwargs["json"], {"client_id": "id", "client_secret": SECRET, "code": "code"})
        self.assertEqual((result["access_token"], result["expires_in"], result["refresh_token"]), ("a", None, ""))

    def test_a_refresh_stores_the_new_pair_and_returns_the_access_token(self):
        connection = mock.Mock(doctype="Shopify Connection", sh_shop_url="shop.myshopify.com")
        connection.name = "shop"
        reply = _response(200, {"access_token": "new", "expires_in": 3600, "refresh_token": "next"})
        order = []
        with _conf(shopify_oauth_client_id="id", shopify_oauth_client_secret=SECRET), \
                mock.patch("frappe.utils.password.get_decrypted_password", return_value="old"), \
                mock.patch("frappe.utils.password.set_encrypted_password",
                           side_effect=lambda *a: order.append("refresh token")) as keep, \
                mock.patch("alaiy_os_connector_shopify.shopify.auth.store_access_token",
                           side_effect=lambda *a, **k: order.append("access token")) as store, \
                mock.patch.object(frappe.db, "commit") as commit, \
                mock.patch.object(oauth.requests, "post", return_value=reply) as post:
            token = oauth.refresh_oauth_token(connection)
        body = post.call_args.kwargs["json"]
        self.assertEqual((body["grant_type"], body["refresh_token"]), ("refresh_token", "old"))
        self.assertEqual(token, "new")
        store.assert_called_once_with(connection, "new", expires_in=3600)
        keep.assert_called_once_with("Shopify Connection", "shop", "next", "sh_refresh_token")
        # store_access_token commits, so the refresh token must already be written when it runs.
        self.assertEqual(order, ["refresh token", "access token"])
        commit.assert_not_called()

    def test_a_refused_refresh_marks_the_store_for_reconnecting(self):
        connection = mock.Mock(doctype="Shopify Connection", sh_shop_url="shop.myshopify.com")
        connection.name = "shop"
        with _conf(shopify_oauth_client_id="id", shopify_oauth_client_secret=SECRET), \
                mock.patch("frappe.utils.password.get_decrypted_password", return_value="old"), \
                mock.patch.object(frappe.db, "commit"), \
                mock.patch.object(oauth.requests, "post", return_value=_response(401)):
            with self.assertRaisesRegex(RuntimeError, "Reconnect"):
                oauth.refresh_oauth_token(connection)
        self.assertEqual(connection.db_set.call_args.args[0]["last_status"], "error")

    def test_a_store_without_a_refresh_token_is_asked_to_reconnect(self):
        connection = mock.Mock(doctype="Shopify Connection")
        connection.name = "shop"
        with mock.patch("frappe.utils.password.get_decrypted_password", return_value=None), \
                mock.patch.object(frappe.db, "commit"):
            with self.assertRaisesRegex(RuntimeError, "Reconnect"):
                oauth.refresh_oauth_token(connection)


class TestRefreshRouting(unittest.TestCase):
    def test_a_store_connected_through_the_app_refreshes_with_the_app_credentials_not_its_own(self):
        settings = mock.Mock()
        settings.get.side_effect = lambda field: "OAuth" if field == "sh_auth_method" else None
        with mock.patch.object(auth.connections, "for_write", return_value=settings), \
                mock.patch.object(oauth, "refresh_oauth_token", return_value="fresh") as refresh:
            self.assertEqual(auth.refresh_and_store_access_token("shop"), "fresh")
        refresh.assert_called_once_with(settings)
        settings.get_password.assert_not_called()

    def _scheduled(self, expires_in_minutes):
        settings = mock.Mock(name="shop")
        settings.get.side_effect = lambda field: "OAuth" if field == "sh_auth_method" else None
        settings.sh_token_expires_at = (
            None if expires_in_minutes is None else add_to_date(now_datetime(), minutes=expires_in_minutes)
        )
        with mock.patch.object(auth, "refresh_and_store_access_token") as refresh:
            sync_jobs._maybe_refresh_token(settings)
        return refresh

    def test_the_scheduled_check_refreshes_a_token_within_ten_minutes_of_expiring(self):
        self._scheduled(5).assert_called_once()

    def test_the_scheduled_check_leaves_a_token_with_time_left_alone(self):
        self._scheduled(45).assert_not_called()

    def test_the_scheduled_check_leaves_a_permanent_token_alone(self):
        self._scheduled(None).assert_not_called()


class TestPrivacyWebhooks(unittest.TestCase):
    def _call(self, topic, body, signature):
        request = mock.Mock(data=body, headers={
            "X-Shopify-Topic": topic, "X-Shopify-Hmac-Sha256": signature, "X-Shopify-Shop-Domain": "shop.myshopify.com",
        })
        return mock.patch.object(frappe, "request", request)

    def test_a_signature_that_does_not_verify_is_refused_with_401(self):
        body = b'{"shop_domain": "shop.myshopify.com"}'
        with _conf(shopify_oauth_client_secret=SECRET), self._call("shop/redact", body, _signed(body, "other")), \
                mock.patch.object(frappe, "enqueue") as enqueue, \
                mock.patch.object(frappe, "response", frappe._dict()):
            result = compliance.receive()
            status = frappe.response.get("http_status_code")
            leaked = frappe.response.get("status_code")
        self.assertEqual((result["ok"], status), (False, 401))
        self.assertIsNone(leaked)   # a plain status_code key would only land in the JSON body, leaving the HTTP status 200
        enqueue.assert_not_called()

    def test_no_secret_on_the_site_refuses_everything(self):
        body = b"{}"
        with _conf(), self._call("shop/redact", body, _signed(body)), mock.patch.object(frappe, "response", frappe._dict()):
            self.assertFalse(compliance.receive()["ok"])

    def test_a_verified_privacy_request_is_answered_at_once_and_queued(self):
        body = json.dumps({"shop_domain": "shop.myshopify.com", "customer": {"id": 7}}).encode()
        with _conf(shopify_oauth_client_secret=SECRET), self._call("customers/redact", body, _signed(body)), \
                mock.patch.object(frappe, "enqueue") as enqueue:
            result = compliance.receive()
        self.assertTrue(result["ok"])
        kwargs = enqueue.call_args.kwargs
        self.assertEqual((kwargs["topic"], kwargs["shop"]), ("customers/redact", "shop.myshopify.com"))

    def test_the_task_names_ids_and_carries_no_personal_details(self):
        payload = {"customer": {"id": 7, "email": "person@example.com", "phone": "555"}, "orders_to_redact": [1, 2]}
        with mock.patch.object(frappe, "get_doc") as get_doc, mock.patch.object(frappe.db, "commit") as commit:
            compliance._write_task("customers/redact", "shop.myshopify.com", payload, None)
        commit.assert_not_called()   # the background job commits when it returns
        description = get_doc.call_args.args[0]["description"]
        self.assertIn("Customer id: 7", description)
        self.assertIn("Order ids: 1, 2", description)
        self.assertNotIn("person@example.com", description)
        self.assertNotIn("555", description)

    def test_an_uninstall_disables_the_connection(self):
        connection = mock.Mock()
        with mock.patch.object(frappe.db, "commit") as commit:
            compliance._handle_uninstall(connection)
        commit.assert_not_called()
        self.assertEqual(connection.db_set.call_args.args[0]["is_enabled"], 0)


if __name__ == "__main__":
    unittest.main()
