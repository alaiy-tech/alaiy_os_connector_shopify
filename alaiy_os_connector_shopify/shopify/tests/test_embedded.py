"""The page inside the Shopify admin: the ID token check, the token exchange and the status it answers.

Needs a site:
    bench --site <site> run-tests --module alaiy_os_connector_shopify.shopify.tests.test_embedded
"""

import time
import unittest
from unittest import mock

import frappe
import jwt

from alaiy_os_connector_shopify import embedded_page
from alaiy_os_connector_shopify.api import embedded
from alaiy_os_connector_shopify.shopify import id_token, oauth

SECRET = "app-secret-for-tests-0123456789abcdef"
CLIENT_ID = "app-client-id"
SHOP = "seller-store.myshopify.com"


def _conf(**values):
    return mock.patch.object(frappe, "conf", frappe._dict(values))


def _token(secret=SECRET, **claims):
    now = int(time.time())
    payload = {
        "iss": f"https://{SHOP}/admin", "dest": f"https://{SHOP}", "aud": CLIENT_ID,
        "exp": now + 60, "nbf": now - 5, "iat": now - 5, "sub": "1", "jti": "x",
    }
    payload.update(claims)
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, secret, algorithm="HS256")


def _app():
    return _conf(shopify_oauth_client_id=CLIENT_ID, shopify_oauth_client_secret=SECRET)


class TestIdToken(unittest.TestCase):
    def test_a_valid_token_gives_the_store_it_was_issued_for(self):
        with _app():
            self.assertEqual(id_token.verify_id_token(_token()), SHOP)

    def test_every_other_token_is_refused(self):
        now = int(time.time())
        refused = {
            "signed with another secret": _token(secret="another-secret-0123456789abcdefghij"),
            "expired": _token(exp=now - 120),
            "not valid yet": _token(nbf=now + 120),
            "issued to another app": _token(aud="another-app"),
            "issuer is another store": _token(iss="https://other.myshopify.com/admin"),
            "destination is not a store": _token(dest="https://evil.example.com", iss="https://evil.example.com/admin"),
            "no expiry": _token(exp=None),
            "not a token": "abc",
            "empty": "",
        }
        with _app():
            for why, token in refused.items():
                with self.subTest(why), self.assertRaises(frappe.AuthenticationError):
                    id_token.verify_id_token(token)

    def test_a_token_signed_with_no_algorithm_is_refused(self):
        unsigned = jwt.encode({"iss": f"https://{SHOP}/admin", "dest": f"https://{SHOP}", "aud": CLIENT_ID,
                               "exp": int(time.time()) + 60, "nbf": 0}, None, algorithm="none")
        with _app(), self.assertRaises(frappe.AuthenticationError):
            id_token.verify_id_token(unsigned)

    def test_nothing_is_accepted_while_the_app_is_not_configured(self):
        with _conf(), self.assertRaises(frappe.AuthenticationError):
            id_token.verify_id_token(_token())


def _connection(connected=True):
    return mock.Mock(is_connected=mock.Mock(return_value=connected))


class TestOpenApp(unittest.TestCase):
    def setUp(self):
        patches = [
            mock.patch.object(embedded, "filelock", mock.MagicMock()),
            mock.patch.object(embedded.frappe, "log_error"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _open(self, connection, token=None):
        with _app(), mock.patch.object(embedded.connections, "by_shop", return_value=connection):
            return embedded.open_app(token or _token())

    def test_a_store_that_already_works_is_shown_as_connected_and_nothing_is_exchanged(self):
        with mock.patch.object(embedded.oauth, "exchange_id_token") as exchange:
            result = self._open(_connection())
        exchange.assert_not_called()
        self.assertEqual(result, {"shop": SHOP, "connected": True})

    def test_the_first_open_trades_the_id_token_and_keeps_the_store(self):
        token = _token()
        with mock.patch.object(embedded.oauth, "exchange_id_token", return_value={
                    "access_token": "a", "scope": "read_products", "expires_in": 3600, "refresh_token": "r"}) as exchange, \
                mock.patch.object(embedded.oauth, "fetch_shop_identity", return_value={"id": "gid://shopify/Shop/1", "name": "Seller"}) as identity, \
                mock.patch.object(embedded.oauth, "upsert_oauth_connection", return_value=_connection()) as upsert:
            result = self._open(None, token=token)
        exchange.assert_called_once_with(SHOP, token)
        identity.assert_called_once_with(SHOP, "a")
        upsert.assert_called_once_with(SHOP, "a", "gid://shopify/Shop/1", scope="read_products", label="Seller",
                                       expires_in=3600, refresh_token="r")
        self.assertTrue(result["connected"])

    def test_a_store_whose_connection_no_longer_works_is_installed_again(self):
        with mock.patch.object(embedded.oauth, "exchange_id_token", return_value={
                    "access_token": "a", "scope": "", "expires_in": 3600, "refresh_token": "r"}) as exchange, \
                mock.patch.object(embedded.oauth, "fetch_shop_identity", return_value={}), \
                mock.patch.object(embedded.oauth, "upsert_oauth_connection", return_value=_connection()):
            self._open(_connection(connected=False))
        exchange.assert_called_once()

    def test_a_refused_exchange_keeps_nothing_and_says_so_plainly(self):
        with mock.patch.object(embedded.oauth, "exchange_id_token", side_effect=RuntimeError("Shopify token exchange failed (HTTP 400).")), \
                mock.patch.object(embedded.oauth, "upsert_oauth_connection") as upsert, \
                self.assertRaises(Exception) as raised:
            self._open(None)
        upsert.assert_not_called()
        self.assertIn("Reload this page", str(raised.exception))
        self.assertNotIn("HTTP 400", str(raised.exception))

    def test_a_bad_token_is_refused_before_any_store_is_read(self):
        with _app(), mock.patch.object(embedded.connections, "by_shop") as by_shop, self.assertRaises(frappe.AuthenticationError):
            embedded.open_app("abc")
        by_shop.assert_not_called()


class TestTokenExchange(unittest.TestCase):
    def test_the_request_is_the_documented_token_exchange_for_an_expiring_offline_token(self):
        reply = mock.Mock(status_code=200, json=mock.Mock(return_value={
            "access_token": "a", "scope": "read_products", "expires_in": 3600, "refresh_token": "r"}))
        with _app(), mock.patch.object(oauth.requests, "post", return_value=reply) as post:
            result = oauth.exchange_id_token(SHOP, "the-id-token")
        self.assertEqual(post.call_args.args[0], f"https://{SHOP}/admin/oauth/access_token")
        self.assertEqual(post.call_args.kwargs["json"], {
            "client_id": CLIENT_ID, "client_secret": SECRET,
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": "the-id-token",
            "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
            "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
            "expiring": 1,
        })
        self.assertEqual(result, {"access_token": "a", "scope": "read_products", "expires_in": 3600, "refresh_token": "r"})

    def test_a_refusal_never_repeats_what_shopify_sent_back(self):
        reply = mock.Mock(status_code=400, json=mock.Mock(return_value={"error": "secret-echo"}))
        with _app(), mock.patch.object(oauth.requests, "post", return_value=reply), self.assertRaises(RuntimeError) as raised:
            oauth.exchange_id_token(SHOP, "t")
        self.assertNotIn("secret-echo", str(raised.exception))


class TestPageRenderer(unittest.TestCase):
    def _page(self, path):
        page = embedded_page.ShopifyAppPage.__new__(embedded_page.ShopifyAppPage)
        page.path = path
        return page

    def test_the_page_is_served_only_where_the_app_is_configured(self):
        with _app():
            self.assertTrue(self._page("shopify-app").can_render())
            self.assertFalse(self._page("somewhere-else").can_render())
        with _conf():
            self.assertFalse(self._page("shopify-app").can_render())
